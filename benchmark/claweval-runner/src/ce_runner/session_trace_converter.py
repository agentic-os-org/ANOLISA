#!/usr/bin/env python3

# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Convert openclaw session JSONL to claw-eval trace JSONL format.

Reads an openclaw session trace file and converts it to the claw-eval
JSONL format expected by the grader, including:
- trace_start
- message events (user, assistant with tool_use/tool_result blocks)
- tool_dispatch events (HTTP-level request/response metadata)
- audit_snapshot events (fetched from mock services)
- trace_end with timing/score placeholders

Usage:
    python session_trace_converter.py \
        --session /path/to/session.jsonl \
        --task-yaml /path/to/task.yaml \
        --output /path/to/output.jsonl \
        --mock-audit http://localhost:9109/rss/audit
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import yaml

    if __package__:
        from .yaml_validation import load_yaml_unique
    else:
        from yaml_validation import load_yaml_unique
except ImportError:
    print("pyyaml required: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

try:
    import httpx
except ImportError:
    print("httpx required: pip install httpx", file=sys.stderr)
    sys.exit(1)


if __package__:
    from .audit_actions import TODO_CREATE_RECEIPT, audit_for_action
    from .json_validation import ensure_utf8_text
    from .mcp_mock_services import (
        _LOOPBACK_HOSTS,
        _shift_url,
        _validate_services_list,
        _validate_tools_list,
    )
    from .mcp_names import mock_mcp_name, sandbox_mcp_name
    from .mcporter_output import bridge_error_status
    from .runtime_paths import validate_output_file_path, validate_runtime_file_path
    from .task_endpoints import validate_tool_endpoints
    from .user_agent_config import load_user_agent_settings
    from .session_order import (
        FAILED_STOP_REASONS,
        INTERRUPTED_STOP_REASONS,
        SessionBoundary,
        _event_sort_key,
        _event_time,
        _session_timestamp,
        active_entries,
        decode_session_event,
        normalize_timestamp,
    )
else:  # Also support running session_trace_converter.py directly.
    from audit_actions import TODO_CREATE_RECEIPT, audit_for_action
    from json_validation import ensure_utf8_text
    from mcp_mock_services import (
        _LOOPBACK_HOSTS,
        _shift_url,
        _validate_services_list,
        _validate_tools_list,
    )
    from mcp_names import mock_mcp_name, sandbox_mcp_name
    from mcporter_output import bridge_error_status
    from runtime_paths import (  # type: ignore[no-redef]
        validate_output_file_path,
        validate_runtime_file_path,
    )
    from task_endpoints import validate_tool_endpoints  # type: ignore[no-redef]
    from user_agent_config import load_user_agent_settings  # type: ignore[no-redef]
    from session_order import (
        FAILED_STOP_REASONS,
        INTERRUPTED_STOP_REASONS,
        SessionBoundary,
        _event_sort_key,
        _event_time,
        _session_timestamp,
        active_entries,
        decode_session_event,
        normalize_timestamp,
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class _PendingCalls:
    """Match replies across successive uses of one OpenClaw call ID."""

    def __init__(self) -> None:
        self.by_name: dict[str, list[dict[str, Any]]] = {}
        self.completed = False
        self.overlapping = False

    def add(self, call: dict[str, Any], source_timestamp: str) -> None:
        self.overlapping = bool(self.by_name)
        # Decide reuse at call time, before a pending sibling can finish.
        if self.completed:
            call["reused_at"] = _event_time(source_timestamp)
        self.by_name.setdefault(call["name"], []).append(call)

    def take(
        self, name: object, reply_timestamp: str, *, require_name: bool
    ) -> dict[str, Any] | None:
        if not self.by_name:
            return None
        if not self.overlapping and not require_name:
            # Older replies without a tool name can still match by ID.
            name = next(iter(self.by_name))
        elif not isinstance(name, str) or not name:
            return None

        # Require a match even for the last call in an overlapping group.
        # A duplicate reply for a completed tool must not consume it.
        matches = self.by_name.get(name)
        if not matches or len(matches) != 1:
            return None
        # A replay can match both the ID and the tool name. Compare only
        # recorded times, never the fallback clock used in the output.
        start = matches[0].get("reused_at")
        if start is not None:
            end = _event_time(reply_timestamp)
            if end is not None and end < start:
                return None
        del self.by_name[name]
        self.completed = True
        return matches[0]


def _message_payload(event: dict) -> dict:
    """Return a message event's object payload, rejecting non-object values."""
    message = event.get("message", {})
    if not isinstance(message, dict):
        raise ValueError("Expected message payload to be an object")
    return message


def _pairing_order(events: list[dict]) -> Iterator[tuple[dict, bool]]:
    """Yield events and whether a reply must match by tool name."""
    # An ID can identify several tools. Count requests and replies separately
    # so a repeated name or a duplicate result cannot displace a later match.
    calls: dict[str, dict[str, int | None]] = defaultdict(dict)
    replies: dict[str, dict[str, int | None]] = defaultdict(dict)
    # Looking backwards lets us spot a reply that follows a request in
    # recorded time even though the request appears later in the file.
    future: dict[str, tuple[datetime, Decimal]] = {}
    early: set[int] = set()
    named_after_request: set[str] = set()
    for index in reversed(range(len(events))):
        event = events[index]
        if event.get("type") != "message":
            continue
        message = _message_payload(event)
        if message.get("role") == "toolResult":
            name = message.get("toolName")
            key = message.get("toolCallId")
            label = name if isinstance(name, str) else ""
            results = replies[key]
            results[label] = index if label not in results else None
            if key in future:
                end = _event_time(_session_timestamp(event))
                if end is not None and future[key] < end:
                    early.add(index)
        elif message.get("role") == "assistant":
            content = message.get("content")
            if content is None or isinstance(content, str):
                continue
            for block in content:
                if block.get("type") == "toolCall" and (key := block.get("id")):
                    tools = calls[key]
                    name = block.get("name", "")
                    tools[name] = index if name not in tools else None
                    # Scanning backwards, these replies follow the request in
                    # file order. A repeated name has no unique reply index.
                    if name in replies.get(key, {}):
                        named_after_request.add(key)
                    start = _event_time(_session_timestamp(event))
                    if start is not None and (key not in future or start < future[key]):
                        future[key] = start

    deferred: dict[int, list[tuple[dict, bool]]] = defaultdict(list)
    for index, event in enumerate(events):
        message = event.get("message")
        require_name = False
        if (
            event.get("type") == "message"
            and isinstance(message, dict)
            and message.get("role") == "toolResult"
        ):
            key = message.get("toolCallId")
            tools = calls.get(key, {})
            results = replies[key]
            name = message.get("toolName")
            call = None
            if len(tools) == 1:
                tool, request = next(iter(tools.items()))
                if len(results) == 1 and next(iter(results.values())) is not None:
                    # A lone legacy reply can still match by ID.
                    call = request
                elif request is not None and tool:
                    # A stray reply must not consume the only request before
                    # its exact match. Earlier rows still need timestamp proof.
                    match = results.get(tool)
                    if match is None:
                        # A replay still identifies the requested tool. Only
                        # moving an early result needs a unique position.
                        require_name = key in named_after_request
                    else:
                        require_name = True
                        # Only a provably stale match leaves room for an
                        # unnamed legacy reply. Equal times prove no order.
                        if not name and match < request:
                            start = _event_time(_session_timestamp(events[request]))
                            end = _event_time(_session_timestamp(events[match]))
                            require_name = not (start is not None and end is not None and end < start)
                        if index == match:
                            call = request
            elif len(tools) > 1 and isinstance(name, str) and name and name in tools:
                # Even if we cannot move this row, it must not answer
                # a different tool that happens to be pending now.
                require_name = True
                if results[name] is not None:
                    call = tools[name]
            if index in early and call is None:
                # ID-only fallback could credit the pending sibling.
                require_name = True
            if call is not None and call > index:
                start = _event_time(_session_timestamp(events[call]))
                end = _event_time(_session_timestamp(event))
                if start is not None and end is not None and start < end:
                    deferred[call].append((event, require_name))
                    continue
        yield event, require_name
        yield from deferred.pop(index, ())


def _elapsed_seconds(
    start: tuple[datetime, Decimal],
    end: tuple[datetime, Decimal],
) -> float:
    """Return elapsed seconds between two full-precision UTC keys."""
    whole_delta = end[0] - start[0]
    whole_seconds = whole_delta.days * 86400 + whole_delta.seconds
    return float(Decimal(whole_seconds) + end[1] - start[1])


_SHORT_TIMEZONES = (
    r"UTC|GMT|WET|WEST|BST|CET|CEST|EET|EEST|EST|EDT|CST|CDT|MST|MDT|"
    r"PST|PDT|AKST|AKDT|HST|IST|JST|KST|HKT|SGT|AEST|AEDT|ACST|ACDT|"
    r"AWST|NZST|NZDT|MSK"
)
_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2} "
    rf"(?:(?:UTC|GMT)(?:[+-]\d{{1,2}}(?::\d{{2}})?)?|(?:{_SHORT_TIMEZONES}))\]\s*"
)


def strip_timestamp_prefix(text: str) -> str:
    """Strip openclaw's timestamp prefix from user message text.

    openclaw CLI prepends a timestamp like ``[Wed 2026-05-27 11:09 GMT+8] ``
    to user messages.  This breaks the claw-eval grader's ``_split_phases``
    method, which looks for ``[user_agent]`` at position 0 to identify the
    clarification phase.  Stripping the prefix restores compatibility.
    """
    return _TIMESTAMP_PREFIX_RE.sub("", text)


def load_task_yaml(path: str | os.PathLike[str]) -> dict:
    task_path = validate_runtime_file_path(path, label="--task-yaml", must_exist=True)
    try:
        with open(task_path, encoding="utf-8-sig") as f:
            data = load_yaml_unique(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"Failed to read --task-yaml {task_path}: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(
            f"Failed to read --task-yaml {task_path}: YAML nesting is too deep"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"Task YAML must be a mapping: {task_path}")
    return data


def _unique_audit_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate field {key!r} in audit JSON object")
        obj[key] = value
    return obj


def _parse_audit_response(resp: Any) -> Any:
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        return json.loads(
            content.decode("utf-8-sig"), object_pairs_hook=_unique_audit_object
        )
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return json.loads(text, object_pairs_hook=_unique_audit_object)
    return resp.json()


def _load_audit_data(path: str | os.PathLike[str]) -> dict:
    audit_path = validate_runtime_file_path(path, label="--audit-data", must_exist=True)
    try:
        with open(audit_path, encoding="utf-8-sig") as f:
            preloaded = json.load(f, object_pairs_hook=_unique_audit_object)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Failed to read --audit-data {audit_path}: {exc}") from exc
    if not isinstance(preloaded, dict):
        raise ValueError(f"Audit data JSON must be an object: {audit_path}")
    return preloaded


def _service_audit_url(svc: dict, port_offset: int = 0) -> str:
    """Derive a service's audit endpoint URL from its reset_endpoint."""
    reset_ep = svc.get("reset_endpoint")
    if not isinstance(reset_ep, str) or not reset_ep:
        return ""
    audit_url = reset_ep.rsplit("/reset", 1)[0] + "/audit"
    return _shift_url(audit_url, port_offset)


class RequiredAuditError(RuntimeError):
    """A mock service could not provide evidence for a required action."""


def _required_audit_services(task: dict) -> set[str]:
    # ExpectedAction.required defaults to True in claw-eval. A service can
    # supply evidence for both optional and required actions.
    return {
        action["service"]
        for action in task.get("expected_actions") or []
        if isinstance(action, dict)
        and isinstance(action.get("service"), str)
        and action.get("required", True)
    }


def fetch_audit_data(task: dict, port_offset: int = 0) -> dict[str, dict]:
    """Fetch audit data from all mock services declared in task.yaml.

    When running in batch mode, mock services are started with port offsets
    (e.g. port 9100 → 9100 + offset).  Pass the same *port_offset* here so
    the converter hits the correct audit endpoint. Raise RequiredAuditError
    when a live request fails for a service with a required action.
    """
    required = _required_audit_services(task)
    audit_data = {}
    services = _validate_services_list(task.get("services"))

    for svc in services:
        if not isinstance(svc, dict):
            continue
        svc_name = svc.get("name")
        audit_url = _service_audit_url(svc, port_offset=port_offset)
        if not svc_name or not audit_url:
            continue
        try:
            # Direct script execution skips the runner's proxy setup.
            # Fetch evidence from the same local worker named in the trace.
            local = urlsplit(audit_url).hostname in _LOOPBACK_HOSTS
            resp = httpx.get(audit_url, timeout=10, trust_env=not local)
            resp.raise_for_status()
            snapshot = _parse_audit_response(resp)
        except Exception as e:
            if svc_name in required:
                if isinstance(e, httpx.HTTPStatusError):
                    reason = f"HTTP {e.response.status_code}"
                elif isinstance(e, json.JSONDecodeError):
                    reason = f"JSONDecodeError: {e}"
                elif isinstance(e, ValueError):
                    reason = str(e) or type(e).__name__
                else:
                    reason = type(e).__name__
                raise RequiredAuditError(f"audit {svc_name} failed ({reason})") from e
            print(
                f"[converter] WARN: Failed to fetch audit from {audit_url}: {e}",
                file=sys.stderr,
            )
            continue

        if svc_name in required and not isinstance(snapshot, dict):
            raise RequiredAuditError(f"audit {svc_name} expected a JSON object")
        audit_data[svc_name] = snapshot

    # A missing service or reset endpoint never reaches the request checks.
    # Wait until all declarations have had a chance to supply the audit.
    missing = required.difference(audit_data)
    if missing:
        names = ", ".join(sorted(missing))
        raise RequiredAuditError(f"Missing required audit endpoint for {names}")
    return audit_data


def parse_openclaw_arguments(args_value: Any) -> dict:
    """Parse openclaw toolCall arguments.

    Openclaw stores arguments as either:
    - A direct dict: {'message_id': 'msg_2001'}
    - A JSON string: '{"kwargs": "{}"}'
    - A dict: {"kwargs": '{"foo": "bar"}'}

    We need to extract the actual tool parameters.
    """
    if isinstance(args_value, dict):
        # Check if it has a 'kwargs' wrapper
        if "kwargs" in args_value:
            kwargs_str = args_value["kwargs"]
            if isinstance(kwargs_str, str):
                try:
                    return json.loads(kwargs_str)
                except json.JSONDecodeError:
                    return {}
            return kwargs_str if isinstance(kwargs_str, dict) else {}
        # Direct dict - return as-is
        return args_value
    elif isinstance(args_value, str):
        try:
            return json.loads(args_value)
        except json.JSONDecodeError:
            return {}
    return {}


def _native_mcp_status(
    result: dict, call_name: str, task_id: str, task_tools: set[str]
) -> int | None:
    """Check task identity before dropping the server prefix from a dispatch."""
    if not call_name.startswith(("ce-mock-", "ce-sb-")):
        return None
    details = result.get("details")
    if not isinstance(details, dict):
        details = {}
    server = details.get("mcpServer")
    tool = details.get("mcpTool")
    matched = (
        isinstance(server, str)
        and isinstance(tool, str)
        and tool
        and call_name == f"{server}__{tool}"
    )
    if not matched:
        # Some archives omit MCP details but keep the same qualified name
        # on both messages. Check it before crediting a declared task tool.
        if result.get("toolName") != call_name:
            return None
        tool = _dispatch_tool_name(call_name, task_id)
        if tool not in task_tools or "__" not in call_name:
            return None
        server = call_name.removesuffix(f"__{tool}")

    mock = server.startswith("ce-mock-")
    if task_id:
        expected = mock_mcp_name(task_id) if mock else sandbox_mcp_name(task_id)
        # Older archives can contain the full key before the 30-character cap.
        legacy = f"ce-mock-{task_id}" if mock else f"ce-sb-{task_id}"
        if server not in (expected, legacy):
            raise ValueError("MCP server does not match the task ID. Check the session and task YAML.")

    # OpenClaw records mock errors in details even when isError is false.
    if not mock or details.get("status") != "error":
        return None
    data = details.get("structuredContent")
    status = data.get("clawEvalStatus") if isinstance(data, dict) else None
    # A named pair can supply missing identity fields, but cannot
    # override conflicting details or imply an HTTP failure by itself.
    if not matched and (
        not task_id
        or details.get("mcpServer", server) != server
        or details.get("mcpTool", tool) != tool
    ):
        return None
    if isinstance(status, int) and 400 <= status < 600:
        return status
    return 500 if matched else None


def derive_response_status(
    response_body: Any, is_error: bool, *, call_name: str = ""
) -> int:
    """Derive the HTTP response status for a tool_dispatch event.

    Openclaw's is_error flag does not reflect HTTP status codes: an MCP tool
    that "successfully" returns a body is marked is_error=False even when the
    underlying mock service responded with an HTTP error (e.g. FastAPI 422 on
    missing fields). To avoid recording such failures as 200, inspect the
    response body for a FastAPI validation-error structure and report 422.

    The native sandbox bridge also returns operation errors as JSON text
    in successful MCP replies. Other tools may use "error" as ordinary data.
    """
    try:
        parsed = response_body
        # Only a top-level object can contain FastAPI's validation detail.
        if isinstance(parsed, str) and parsed.lstrip().startswith("{"):
            parsed = json.loads(parsed)
        if isinstance(parsed, dict):
            detail = parsed.get("detail")
            if isinstance(detail, list) and detail and all(
                isinstance(item, dict)
                and "type" in item
                and "loc" in item
                and "msg" in item
                for item in detail
            ):
                return 422
            if (
                isinstance(call_name, str)
                and call_name.startswith("ce-sb-")
                and "__" in call_name
            ):
                error = parsed.get("error")
                if isinstance(error, str) and error.strip():
                    return 500
                # /exec returns -1 for timeout and -N for a signal. Positive
                # codes are completed commands, e.g. grep finding no match.
                if call_name.endswith("__Bash"):
                    code = parsed.get("exit_code")
                    if type(code) is int and code < 0:
                        return 500
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return 500 if is_error else 200


def _tool_result_status(
    body: str, blocks: list[dict[str, str]], is_error: bool, call_name: str
) -> int:
    """Prefer a complete JSON response over its individual text fragments."""
    if len(blocks) == 1:
        return derive_response_status(body, is_error, call_name=call_name)
    # An inner object in a split response may contain ordinary file data.
    if body.lstrip().startswith(("{", "[")):
        try:
            joined = json.loads(body)
        except (ValueError, RecursionError):
            pass
        else:
            return derive_response_status(joined, is_error, call_name=call_name)

    # A diagnostic block can accompany the actual operation result. Keep
    # a specific validation status even if another block indicates failure.
    status = 500 if is_error else 200
    for block in blocks:
        code = derive_response_status(block["text"], False, call_name=call_name)
        if code == 422:
            return code
        if code == 500:
            status = code
    return status


def _record_poll_output(launch: dict, body: str, notice: str) -> None:
    """Keep a single complete receipt. Unread chunks may omit intervening text."""
    chunk = body.removesuffix(notice)
    if not chunk.strip() or chunk == "(no new output)":
        return
    parsed = None
    if body.endswith(notice) and chunk.lstrip().startswith("{"):
        try:
            parsed = json.loads(chunk)
        except (ValueError, RecursionError):
            pass
    if isinstance(parsed, dict) and derive_response_status(parsed, False) == 422:
        launch["poll_validation_error"] = True
    # A second nonempty chunk makes even a complete object ambiguous.
    if "poll_receipt" not in launch and isinstance(parsed, dict):
        launch["poll_receipt"] = chunk
    else:
        launch["poll_receipt"] = None


def _link_process_polls(
    calls_by_message: dict[int, list[tuple[str, dict]]], *, undated_dialogue: bool
) -> None:
    """Join launches to their first terminal poll in trace order."""
    groups = list(calls_by_message.values())
    if not undated_dialogue:
        # Calls share the timestamp of their assistant message. Keep ties
        # stable, just like the final sort of messages and dispatches.
        groups.sort(key=lambda group: _event_sort_key(group[0][1]))
    pending: dict[str, dict] = {}
    for calls in groups:
        for _, call in calls:
            details = call.get("process_details")
            if not details:
                continue
            session = details.get("sessionId")
            if not isinstance(session, str) or not session.strip():
                continue
            state = details.get("status")
            if call["name"] == "exec":
                if state == "running":
                    pending[session] = call
                continue

            request = call["input"]
            if (
                not isinstance(request, dict)
                or request.get("action") != "poll"
                or request.get("sessionId") != session
            ):
                continue
            launch = pending.get(session)
            if launch is None:
                continue
            target = launch.get("mcporter_transport_for")
            if target and state in ("running", "completed", "failed"):
                call["mcporter_transport_for"] = target
                # Older transcripts may only have unread output plus a
                # process notice. Recognize a complete validation response
                # before a later poll consumes the remaining output.
                notice = (
                    "\n\nProcess still running."
                    if state == "running"
                    else "\n\nProcess exited with code 0."
                )
                _record_poll_output(launch, call["result"], notice)
                if call["response_status"] == 422:
                    launch["poll_validation_error"] = True
            if state == "running":
                # OpenClaw polls return unread output. A diagnostic may
                # already have been consumed before the final poll.
                if _mcporter_error(call["result"]):
                    launch["poll_error"] = True
            elif state in ("completed", "failed"):
                launch["terminal_poll"] = call
                del pending[session]


def _prepare_shell_command(command: str) -> str:
    """Handle continuations, comments and redirection descriptors before shlex."""
    if "\\\n" not in command and ">" not in command and "<" not in command and "#" not in command:
        return command
    quote = ""
    word_start = 0
    parts = []
    chars = iter(command)
    for char in chars:
        # shlex treats a hash inside a word as a comment too. Only skip
        # unquoted comments at word boundaries, retaining the line break.
        if char == "#" and not quote and len(parts) == word_start:
            if "\n" not in chars:
                break
            char = "\n"
        if char == "\\" and quote != "'":
            # Consume pairs together so an escaped backslash cannot join
            # commands and an escaped quote cannot change the quoting mode.
            following = next(chars, "")
            if following != "\n":
                parts.extend((char, following))
            continue
        if char == quote:
            quote = ""
        elif not quote and char in ("'", '"'):
            quote = char
        if not quote and char in " \t\r\n;&|()<>":
            # Only bare digits touching a redirect are a descriptor. After
            # shlex, 2>file, '2'>file and 2 >file would be indistinguishable.
            if char in "<>":
                word = "".join(parts[word_start:])
                if word.isascii() and word.isdigit():
                    del parts[word_start:]
            word_start = len(parts) + 1
        parts.append(char)
    return "".join(parts)


def _mcporter_error(body: str) -> bool:
    # Diagnostics occupy their own lines. splitlines() also splits Unicode
    # separators inside valid JSON strings.
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return any(line.lstrip().startswith("Error:") for line in lines)


# MCPorter call switches consume no value. Other long options take a value
# but only tool arguments belong in the virtual request.
_MCPORTER_SWITCHES = {
    "--allow-http",
    "--insecure",
    "--yes",
    "--tail-log",
    "--no-oauth",
    "--raw",
    "--raw-strings",
    "--no-coerce",
}
_MCPORTER_CALL_OPTIONS = {
    "--http-url",
    "--sse",
    "--stdio",
    "--stdio-arg",
    "--env",
    "--header",
    "--cwd",
    "--name",
    "--description",
    "--persist",
    "--output",
    "--timeout",
    "--server",
    "--mcp",
    "--tool",
    "--save-images",
}


def _mcporter_expression_args(text: str) -> str:
    """Translate literal call arguments to the existing inline JSON form."""
    if text.startswith("{"):
        fields = json.loads(text)
    else:
        fields = {}
        decoder = json.JSONDecoder()
        key = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*")
        comma = re.compile(r"\s*,\s*")
        simple_string = re.compile(r"'([^'\\\r\n]*)'")
        pos = 0
        while pos < len(text):
            match = key.match(text, pos)
            if not match:
                raise ValueError("expected a named argument")
            # Let the decoder consume embedded commas, quotes and nested JSON.
            literal = simple_string.match(text, match.end())
            if literal:
                fields[match[1]], pos = literal[1], literal.end()
            else:
                fields[match[1]], pos = decoder.raw_decode(text, match.end())
            if pos == len(text):
                break
            separator = comma.match(text, pos)
            if not separator:
                raise ValueError("expected a comma between arguments")
            pos = separator.end()

    payload = json.dumps(fields, ensure_ascii=False, allow_nan=False)
    payload.encode("utf-8")
    return payload


def _mcporter_arguments(
    parameters: list[str], targets: int, schema: Any
) -> dict[str, Any]:
    """Reconstruct inline fields without executing the command or reading files."""
    payload: dict[str, Any] = {}
    named: dict[str, str] = {}
    values = []
    tokens = iter(parameters)
    for part in tokens:
        if part == "--":
            values.extend(tokens)
            break
        flag, equals, value = part.partition("=")
        if flag in ("--args", "--params", "--json"):
            try:
                obj = json.loads(value if equals else next(tokens, ""))
            except (ValueError, RecursionError):
                return {}
            if not isinstance(obj, dict):
                return {}
            payload.update(obj)
            continue
        if flag.startswith("--"):
            if flag in _MCPORTER_SWITCHES:
                continue
            if not equals:
                value = next(tokens, None)
                if value is None or value == "--":
                    break
            if flag not in _MCPORTER_CALL_OPTIONS:
                payload[flag[2:]] = value
            continue
        if targets:
            targets -= 1
            continue
        # The first delimiter owns the rest, including a URL's query string.
        pair = re.fullmatch(r"([^:=]+)(:=|:|=)(.*)", part, re.DOTALL)
        if pair:
            key, delimiter, value = pair.groups()
            if delimiter == ":" and not value:
                value = next(tokens, "")
            named[key] = value
        else:
            values.append(part)
    # MCPorter reserves named fields before binding positional values in
    # the order advertised by the FastMCP handler. Never guess a field
    # from the response or shift a value past a non-text parameter.
    payload.update(named)
    fields = schema.get("properties") if isinstance(schema, dict) else None
    if values and isinstance(fields, dict):
        remaining = [key for key in fields if key not in payload]
        slots = remaining[: len(values)]
        if len(slots) == len(values) and all(
            isinstance(fields[key], dict) and fields[key].get("type") == "string"
            for key in slots
        ):
            payload.update(zip(slots, values))
    return payload


def _fastmcp_request(params: dict[str, Any], schema: Any) -> dict[str, Any]:
    """Restore string lists accepted by FastMCP without guessing from text alone."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return params

    request = params.copy()
    for key, value in params.items():
        if not isinstance(value, str):
            continue
        field = properties.get(key)
        if not isinstance(field, dict) or field.get("type") != "array":
            continue
        items = field.get("items")
        if not isinstance(items, dict) or items.get("type") != "string":
            continue
        try:
            entries = json.loads(value)
            if not isinstance(entries, list) or not all(
                isinstance(entry, str) for entry in entries
            ):
                continue
            # JSON accepts unpaired surrogates that the UTF-8 trace cannot store.
            for entry in entries:
                entry.encode("utf-8")
        except (ValueError, RecursionError):
            continue
        request[key] = entries
    return request


def _mcporter_call_args(argv: list[str]) -> list[str]:
    """Match MCPorter's global option extraction before it selects a command."""
    options = {"--config", "--root", "--log-level", "--oauth-timeout"}
    remaining = []
    tokens = iter(argv)
    for token in tokens:
        if token == "--":
            remaining.append(token)
            remaining.extend(tokens)
            break
        flag, inline, value = token.partition("=")
        if flag not in options:
            remaining.append(token)
            continue
        if not inline:
            value = next(tokens, "")
            # Dots and slashes distinguish paths like --team.json from flags.
            # MCPorter treats registered short flags as options even with =.
            if (
                value == "--"
                or re.fullmatch(r"--[A-Za-z][A-Za-z0-9-]*(?:=.*)?", value)
                or value.partition("=")[0] in ("-h", "-v", "-V")
            ):
                return []
        if not value.strip():
            return []
    if not remaining:
        return []
    # MCPorter also routes a dotted selector directly to the call command.
    if remaining[0] == "call":
        remaining = remaining[1:]
    elif not (remaining[0].startswith("claw-eval-") and "." in remaining[0]):
        return []

    # A bare "help" can be an option value. Explicit help flags are
    # options in their own right. A separator ends option processing.
    takes_value = False
    for arg in remaining:
        if arg == "--":
            break
        if arg in ("--help", "-h") or (arg == "help" and not takes_value):
            return []
        takes_value = (
            arg.startswith("--") and "=" not in arg and arg not in _MCPORTER_SWITCHES
        )

    if remaining and "(" in remaining[0] and not remaining[0].startswith("-"):
        selector, _, args = remaining[0].partition("(")
        if not re.fullmatch(r"claw-eval-[^.\s]+\.[^.\s]+", selector.strip()):
            return []
        if not args.endswith(")"):
            return []
        try:
            payload = _mcporter_expression_args(args[:-1].strip())
        except (ValueError, RecursionError):
            return []
        # MCPorter applies the expression after JSON flags, before named pairs.
        end = remaining.index("--") if "--" in remaining else len(remaining)
        if any(
            arg.partition("=")[0] in ("--server", "--mcp", "--tool")
            for arg in remaining[1:end]
        ):
            return []
        remaining[0] = selector.strip()
        remaining[end:end] = ["--args", payload]
    return remaining


def _mcporter_tool(arguments: list[str]) -> tuple[str, int] | None:
    """Return the tool and the number of positional tokens used to select it."""
    server = tool = None
    positional = []
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            break
        if not token.startswith("--"):
            positional.append(token)
            continue
        flag, inline, value = token.partition("=")
        if flag in _MCPORTER_SWITCHES:
            continue
        if not inline:
            value = next(tokens, "")
            if value == "--" or re.fullmatch(r"--[A-Za-z][A-Za-z0-9-]*(?:=.*)?", value):
                return None
        if flag in ("--server", "--mcp"):
            server = value
        elif flag == "--tool":
            tool = value

    names = iter(positional)
    targets = int(server is None)
    if server is None:
        selector = next(names, "")
        if not selector.startswith("claw-eval-"):
            return (selector, targets) if tool is None else None
        server, _, dotted = selector.partition(".")
        if tool is None and dotted:
            tool = dotted
    if not server.startswith("claw-eval-") or server == "claw-eval-":
        return None
    if tool is None:
        tool = next(names, "")
        targets += 1
    return tool, targets


def _shell_setup_end(command: str) -> int:
    """Find the first command after silent shell setup, before shlex loses lines."""
    start = 0
    while start < len(command):
        end = command.find("\n", start)
        if end == -1:
            end = len(command)
        line = command[start:end].strip(" \t")
        # Other set flags can print output or even skip execution (-n).
        if (
            line
            and not line.startswith("#")
            and not re.fullmatch(r"set(?:[ \t]+-[eu]+)+(?:[ \t]+#.*)?", line)
        ):
            break
        start = min(end + 1, len(command))
    return start


def _parse_mcporter_call(
    command: str, schemas: dict[str, Any], *, start_only: bool = False
) -> tuple[str, dict[str, Any], bool] | None:
    """Recognize supported mcporter calls and retain shell argument boundaries."""
    if not isinstance(command, str):
        return None
    command = command.lstrip(" \t\n")
    setup = 0
    if not start_only and command.startswith(("set", "#")):
        setup = _shell_setup_end(command)
    command = _prepare_shell_command(command[setup:])
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None

    redirects = {">", ">>", "<", ">&", "<&", "&>", "&>>", "<<<", "<>"}
    command_boundaries = {";", "&&", "||", "|", "&", "("}
    # Once simple commands are split, a remaining ";" token may be a
    # literal argument. Only the first word can name the executable.
    candidates = tokens[:1] if start_only else tokens[:-1]
    for index, token in enumerate(candidates):
        if token.rsplit("/", 1)[-1] != "mcporter":
            continue
        if index and tokens[index - 1] not in command_boundaries:
            continue
        standalone = False
        if index == 0:
            # A compound command reports the shell's exit code, which may belong
            # to a different process. Redirection alone still runs a single command.
            # shlex groups adjacent operators such as "&&(" into one token.
            # Quoted newlines survive in tokens, while shell line breaks do not.
            parts = tokens[:-1] if tokens[-1] == ";" else tokens
            standalone = command.strip().count("\n") == sum(
                part.count("\n") for part in parts
            ) and not any(
                part
                and not part.strip(lexer.punctuation_chars)
                and part not in redirects
                for part in parts
            )
            # A setup line can only establish a new match for a single call.
            if setup and not standalone:
                continue
        argv = []
        remaining = iter(tokens[index + 1 :])
        for part in remaining:
            if part in command_boundaries or part == ")":
                break
            if part in redirects:
                # The shell consumes the target even after MCPorter's --.
                next(remaining, None)
            else:
                argv.append(part)
        arguments = _mcporter_call_args(argv)
        if arguments:
            break
    else:
        return None

    target = _mcporter_tool(arguments)
    if target is None or not target[0] or target[0] not in schemas:
        return None

    tool_name, targets = target
    input_params = _mcporter_arguments(arguments, targets, schemas[tool_name])
    return tool_name, input_params, standalone


# A mock service can expose several reads and writes under the same origin.
# Its write receipt contains the object also appended to the action list.
# The path is only needed for older logs that omit the response body.
_ACTION_RECEIPTS = {
    "created_events": ("created", "event", "/calendar/events/create"),
    "drafts": ("draft_saved", "draft", "/gmail/drafts/save"),
    "sent": ("sent", "message", "/gmail/send"),
    "sent_messages": ("sent", "message", "/gmail/send"),
    "submitted_reports": ("submitted", "report", "/finance/report/submit"),
    "exported_reports": ("exported", "report", "/crm/export"),
    "orders": ("created", "order", "/inventory/orders/create"),
    "updated_tickets": ("updated", "ticket", "/helpdesk/tickets/update"),
    "updated_jobs": ("updated", "job", "/scheduler/jobs/update"),
    "updated_tasks": ("updated", "task", "/todo/tasks/update"),
    "created_tasks": TODO_CREATE_RECEIPT,
    "shared": ("shared", "record", "/notes/share"),
    "published": ("published", "record", "/rss/publish"),
}


def _produced_action(call: dict, key: str, actions: list) -> bool:
    status, field, path = _ACTION_RECEIPTS[key]
    if "response_body" not in call:
        return call.get("endpoint") == path
    body = call["response_body"]
    return (
        isinstance(body, dict)
        and body.get("status") == status
        and field in body
        and body[field] in actions
    )


def _matches_request(args: dict, request: Any, mcporter: bool) -> bool:
    """Compare supplied fields only. The service may add optional defaults."""
    if not args or not isinstance(request, dict):
        return False
    for key, value in args.items():
        if key not in request:
            return False
        observed = request[key]
        # Inline pairs arrive as text, JSON payloads can already be typed.
        # Preserve string IDs (including leading zeros) and the dispatch itself.
        if mcporter and isinstance(value, str) and not isinstance(observed, str):
            try:
                value = json.loads(value)
            except ValueError:
                return False
        if type(value) is not type(observed) or value != observed:
            return False
    return True


def _dispatch_tool_name(name: str, task_id: str) -> str:
    """Strip the complete task server key before interpreting the delimiter."""
    # A readable key may contain '__' or end in '_'. Older sessions also
    # used the full task ID for long keys. Hashed keys contain no underscores.
    if task_id:
        for prefix in (f"ce-mock-{task_id}__", f"ce-sb-{task_id}__"):
            if name.startswith(prefix):
                return name[len(prefix) :]
    return name.split("__", 1)[-1]


def _native_dispatch(
    name: str, args: dict, task_id: str, schemas: dict[str, Any]
) -> tuple[str, dict]:
    """Match the task's FastMCP inputs for both grading and audit ownership."""
    tool = _dispatch_tool_name(name, task_id)
    if (
        task_id
        and tool in schemas
        and isinstance(args, dict)
        and name in (f"{mock_mcp_name(task_id)}__{tool}", f"ce-mock-{task_id}__{tool}")
    ):
        args = _fastmcp_request(args, schemas[tool])
    return tool, args


def _branch_commands(command: str) -> Iterator[str]:
    """Keep simple commands separate before shlex loses unquoted newlines."""
    if not isinstance(command, str):
        return
    quote = ""
    start = pos = 0
    while pos < len(command):
        char = command[pos]
        if char == "\\" and quote != "'":
            pos += 2
            continue
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (pos == start or command[pos - 1] in " \t"):
            yield command[start:pos]
            pos = command.find("\n", pos)
            if pos < 0:
                return
            start = pos + 1
        elif command.startswith("<<<", pos):
            pos += 3
            continue
        elif command.startswith("<<", pos):
            # A here-document can contain arbitrary command examples.
            yield command[start:pos]
            return
        elif char in "\n;|&()":
            if char == "&" and (
                (pos and command[pos - 1] in "<>") or command.startswith("&>", pos)
            ):
                pos += 1
                continue
            yield command[start:pos]
            start = pos + 1
        pos += 1
    yield command[start:]


def _branch_calls(
    records: list[dict],
    active: list[dict],
    schemas: dict[str, Any],
    urls: dict,
    task_id: str,
) -> dict:
    """Index the original call entries, including ancestors of shortened results."""
    tools = set(schemas)
    active_ids = {event.get("id") for event in active}
    calls = defaultdict(list)
    for event in records:
        message = event.get("message")
        if event.get("type") != "message" or not isinstance(message, dict):
            continue
        content = message.get("content")
        if message.get("role") != "assistant" or not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "toolCall":
                continue
            name = block.get("name")
            if not isinstance(name, str):
                continue
            args = parse_openclaw_arguments(block.get("arguments", {}))
            if not isinstance(args, dict):
                continue
            mcporter = name == "exec"
            if mcporter:
                # A single result supports only one virtual dispatch, but
                # any command in that exec could have produced a write.
                requests = []
                for part in _branch_commands(args.get("command", "")):
                    if not part.strip():
                        continue
                    parsed = _parse_mcporter_call(part, schemas, start_only=True)
                    if parsed:
                        requests.append((parsed[0], parsed[1]))
            else:
                requests = [_native_dispatch(name, args, task_id, schemas)]
            for tool, params in requests:
                if tool in tools and isinstance(urls.get(tool), str):
                    path = urlsplit(urls[tool])[:3]
                    calls[path].append(
                        (event.get("id") in active_ids, params, mcporter)
                    )
    return calls


def _branch_audit_keys(task: dict) -> list[tuple[str, str]]:
    """Include the evidence the grader reads from each required service."""
    required = _required_audit_services(task)
    keys = []
    for action in task.get("expected_actions") or []:
        if not isinstance(action, dict):
            continue
        service, key = action.get("service"), action.get("action_key")
        if service == "gmail" and key == "sent" and service in required:
            # T041zh/T042 credit drafts instead of a send. T031zh/T032
            # show the judge both lists even though sending is optional.
            keys.extend([("gmail", "sent"), ("gmail", "drafts")])
        elif action.get("required", True):
            keys.append((service, key))
    return list(dict.fromkeys(keys))


def _check_branch_audit(
    task: dict, audits: dict, audit_urls: dict, branch_calls: dict
) -> None:
    """Do not credit a discarded write without evidence of active ownership."""
    if not branch_calls:
        return
    for service, key in _branch_audit_keys(task):
        audit = audit_for_action(audits, service, key).get(service)
        actions = audit.get(key) if isinstance(audit, dict) else None
        if not actions:
            continue
        origin = urlsplit(audit_urls.get(service, ""))[:2]
        for call in audit.get("calls") or []:
            endpoint = call.get("endpoint") if isinstance(call, dict) else None
            if not isinstance(endpoint, str):
                continue
            candidates = branch_calls.get((*origin, endpoint), ())
            if all(active for active, _, _ in candidates):
                continue
            if key in _ACTION_RECEIPTS and isinstance(actions, list):
                if not _produced_action(call, key, actions):
                    continue
                # Neither missing evidence nor two identical requests can
                # establish which branch produced the recorded action.
                owners = {
                    active
                    for active, args, mcporter in candidates
                    if _matches_request(args, call.get("request_body"), mcporter)
                }
                if owners == {True}:
                    continue
            elif any(active for active, _, _ in candidates):
                # Unknown action formats retain the original endpoint check.
                continue
            raise RequiredAuditError(
                f"Required {service} audit may include a write from a discarded "
                "session branch. Retry the trial with fresh services."
            )


def _prompt_media_loads(first: dict) -> Iterator[dict]:
    """Mirror the native runner's loaded images before the initial prompt."""
    message = first.get("message", {})
    if message.get("role") != "user":
        return
    blocks = message["content"]
    if blocks and blocks[0].get("text", "").startswith("[user_agent]\n"):
        return
    for block in blocks:
        if block["type"] != "image":
            continue
        data, mime = block["data"], block["mime_type"]
        if not data or not isinstance(data, str):
            continue
        if not isinstance(mime, str) or not mime.startswith("image/"):
            continue
        try:
            payload = base64.b64decode(data, validate=True)
        except ValueError:
            # Even an error event counts as an image in some graders.
            continue
        source = block["source_path"]
        yield {
            "type": "media_load",
            "trace_id": first["trace_id"],
            "timestamp": first["timestamp"],
            "modality": "image",
            "source_path": source if isinstance(source, str) else "",
            "mime_type": mime,
            "size_bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "status": "loaded",
        }


def _tool_result_image_blocks(content: list[Any]) -> list[dict[str, Any]]:
    """Copy image blocks from a tool result without changing their payload."""
    images = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "image":
            continue
        images.append({
            "type": "image",
            "data": block.get("data", ""),
            "mime_type": block.get("mime_type") or block.get("mimeType", "image/jpeg"),
            "source_path": block.get("source_path"),
        })
    return images


def _tool_result_image_message(
    trace_id: str, timestamp: str, images: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Keep tool-result visual evidence on a separate user trace message."""
    if not images:
        return None
    return {
        "type": "message",
        "trace_id": trace_id,
        "message": {
            "role": "user",
            "content": images,
            "reasoning_content": None,
        },
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "timestamp": timestamp,
    }


def _is_tool_followup_message(
    event: dict[str, Any], image_events: set[int]
) -> bool:
    """Identify synthetic user rows that continue a tool result."""
    if event.get("type") != "message":
        return False
    if id(event) in image_events:
        return True
    content = event.get("message", {}).get("content", [])
    if not isinstance(content, list) or not content:
        return False
    first = content[0]
    return isinstance(first, dict) and first.get("type") == "tool_result"


def _restore_usage_counts(message: dict, line: str) -> None:
    """Recover decimal counts before a rounded float can look like an integer."""
    usage = message.get("usage")
    if message.get("role") != "assistant" or not isinstance(usage, dict):
        return
    # Ordinary integer counts need no second decode. Restrict the conversion
    # to these two fields so timestamps and tool arguments keep their types.
    literals = None
    for field in ("input", "output"):
        value = usage.get(field)
        if not isinstance(value, float) or not value.is_integer():
            continue
        if literals is None:
            literals = json.loads(line, parse_float=str)["message"]["usage"]
        try:
            count = Decimal(literals[field])
        except InvalidOperation:
            count = None
        # Only _usage_count on the active branch should reject invalid counts.
        usage[field] = int(count) if count is not None and count == count.to_integral_value() else None


def _usage_count(usage: dict, field: str) -> int:
    """Keep the audit's integral counts usable by the integer-only grading reader."""
    value = usage.get(field, 0)
    if isinstance(value, str) or (isinstance(value, float) and value.is_integer()):
        try:
            value = int(value)
        except ValueError:
            pass
    # A JSON boolean is an int subclass but never a token measurement.
    if type(value) is not int or value < 0:
        raise ValueError(f"Expected a non-negative integer for assistant usage.{field}")
    return value


def _trace_destination(output: Path | str, *inputs: str | os.PathLike[str]) -> Path:
    """Follow output symlinks, but never publish a trace over its own inputs."""
    return validate_output_file_path(output, *inputs, label="--output")


def convert_session_to_trace(
    session_path: str,
    task: dict,
    output_path: str,
    mock_port_offset: int = 0,
    preloaded_audit_data: dict | None = None,
    *,
    user_agent_rounds: int | None = None,
    user_agent_done: bool = False,
    env_snapshot_id: str | None = None,
) -> dict:
    """Convert an openclaw session JSONL to claw-eval trace JSONL.

    When *preloaded_audit_data* is provided (a dict keyed by service name),
    it is used directly instead of fetching from live mock services.  This
    prevents cross-trial audit contamination when mock services have already
    been reset by a subsequent trial.

    Returns metadata about the conversion.
    """
    session_file = validate_runtime_file_path(
        session_path, label="--session", must_exist=True
    )
    out_path = _trace_destination(output_path, session_file)
    trace_id = str(uuid.uuid4())
    task_id = task.get("task_id", "unknown")
    # ToolInjector strips the YAML ID before registering its servers.
    raw_id = task.get("task_id")
    server_task_id = raw_id.strip() if isinstance(raw_id, str) else ""
    model = "openclaw"

    # Read session events
    session_events = []
    boundary = SessionBoundary()
    with open(session_file, encoding="utf-8-sig") as f:
        for line_number, line in enumerate(f, start=1):
            line = line.strip()
            if line:
                try:
                    event = decode_session_event(line, line_number)
                except json.JSONDecodeError:
                    # The shared reader rejects broken objects before this point.
                    continue
                if not isinstance(event, dict):
                    # Non-object JSON lines are diagnostics like plain text.
                    continue
                if not isinstance(event, dict):
                    continue
                # Tool dispatches and the final answer must come from one session.
                if problem := boundary.observe(event):
                    raise ValueError(f"{problem.capitalize()} at line {line_number}")
                # Normalize once for message conversion and final_text extraction.
                message = event.get("message")
                if isinstance(message, dict):
                    _restore_usage_counts(message, line)
                    raw_content = message.get("content")
                    if isinstance(raw_content, str):
                        message["content"] = (
                            [{"type": "text", "text": raw_content}] if raw_content else []
                        )
                    elif raw_content is None:
                        message["content"] = []
                session_events.append(event)

    records = session_events
    session_events = list(active_entries(records, lambda event: event))

    # 1. Use the same time bounds for trace_start and elapsed time.
    first_ts = now_iso()
    first = latest = None
    undated_dialogue = False
    for event in session_events:
        ts = _session_timestamp(event)
        instant = _event_time(ts)
        if instant is None:
            # Decide before selecting any turn. Even a late timestamp gap
            # switches both the final answer and stop reason to file order.
            if event.get("type") == "message":
                role = _message_payload(event).get("role")
                if role in ("user", "assistant"):
                    undated_dialogue = True
            continue
        if first is None or instant < first:
            first = instant
            first_ts = normalize_timestamp(ts)
        if latest is None or instant > latest:
            latest = instant

    # 2. Convert messages and collect tool dispatches.
    # Track tool calls for tool_dispatch events
    tool_call_map: dict[str, _PendingCalls] = defaultdict(_PendingCalls)
    tool_dispatches = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_turns = 0
    last_assistant_key = None
    last_stop_reason = None
    ua_settings = load_user_agent_settings(task)
    enabled = ua_settings.enabled
    max_rounds = ua_settings.max_rounds if enabled else 0
    if user_agent_rounds is not None and not 0 <= user_agent_rounds <= max_rounds:
        raise ValueError("UserAgent reply count outside the task's round limit")
    observed_replies = 0
    wall_start = None
    wall_end = None

    body_events = []
    image_events: set[int] = set()
    calls_by_message: dict[int, list[tuple[str, dict]]] = defaultdict(list)

    tools = _validate_tools_list(task.get("tools"))
    tool_schemas = {
        name: tool.get("input_schema")
        for tool in tools
        if isinstance(name := tool.get("name"), str)
    }
    task_tools = set(tool_schemas)
    endpoint_urls = {}
    for endpoint in validate_tool_endpoints(task):
        url = endpoint.get("url", "")
        if isinstance(url, str):
            url = _shift_url(url, mock_port_offset)
        endpoint_urls.setdefault(endpoint["tool_name"], url)

    branch_calls = {}
    if len(records) != len(session_events) and _required_audit_services(task):
        branch_calls = _branch_calls(
            records, session_events, tool_schemas, endpoint_urls, server_task_id
        )
    del records

    # --- mcporter extraction helper ---
    def _try_extract_mcporter_dispatch(
        tool_call_id: str, tc_info: dict, trace_id: str,
    ) -> dict | None:
        """If an exec call uses mcporter, return a virtual tool_dispatch for the actual tool."""
        parsed = tc_info.get("mcporter")
        if parsed is None:
            return None
        tool_name, input_params, standalone = parsed

        # Build virtual tool_dispatch
        endpoint_url = endpoint_urls.get(tool_name, "")

        result_body = tc_info.get("result", "")
        status = tc_info["response_status"]
        if status == 200 and standalone:
            details = tc_info.get("process_details", {})
            output = None
            if details.get("status") == "running":
                # Only substitute poll evidence in the virtual dispatch.
                poll = tc_info.get("terminal_poll", {})
                details = poll.get("process_details", {})
                result_body = poll.get("result", result_body)
                status = poll.get("response_status", 500)
                if (
                    type(details.get("exitCode")) is not int
                    or details.get("exitSignal")
                    or tc_info.get("poll_error")
                ):
                    status = 500
                output = details.get("aggregated")
                if (
                    status == 200
                    and details.get("status") == "completed"
                    and details.get("exitCode") == 0
                    and not (isinstance(output, str) and output.strip())
                    and not _mcporter_error(result_body)
                ):
                    if tc_info.get("poll_validation_error"):
                        status = 422
                    else:
                        output = tc_info.get("poll_receipt")
            elif (
                details.get("status") == "completed"
                and type(details.get("exitCode")) is int
                and details["exitCode"] == 0
            ):
                output = details.get("aggregated")

            # Foreground text can include OpenClaw warnings. Polls display
            # only unread output and an exit notice. Keep diagnostics from
            # either display while restoring the tool's own JSON body.
            if isinstance(output, str) and output.strip():
                if status == 200:
                    status = (
                        500
                        if _mcporter_error(result_body)
                        else derive_response_status(output, False)
                    )
                result_body = output
            code = details.get("exitCode")
            if details.get("status") == "failed" or (type(code) is int and code != 0):
                status = 500
        if status == 200 and _mcporter_error(result_body):
            status = 500
        if status == 200:
            status = bridge_error_status(result_body) or status

        return {
            "type": "tool_dispatch",
            "trace_id": trace_id,
            "tool_use_id": f"mcporter_{tool_call_id}",
            "tool_name": tool_name,
            "endpoint_url": endpoint_url,
            "request_body": _fastmcp_request(input_params, tool_schemas[tool_name]),
            "response_status": status,
            "response_body": result_body,
            "latency_ms": 0.0,
            "timestamp": tc_info.get("timestamp", now_iso()),
        }

    def _make_tool_dispatch(tool_id: str, tc_info: dict):
        """Build a tool_dispatch event from tool_call_map entry."""
        tool_name, request = _native_dispatch(
            tc_info["name"], tc_info.get("input", {}), server_task_id, tool_schemas
        )

        endpoint_url = endpoint_urls.get(tool_name, "") if tool_name in task_tools else ""

        return {
            "type": "tool_dispatch",
            "trace_id": trace_id,
            "tool_use_id": tool_id,
            "tool_name": tool_name,
            "endpoint_url": endpoint_url,
            "request_body": request,
            "response_status": tc_info["response_status"],
            "response_body": tc_info.get("result", ""),
            "latency_ms": 0.0,
            "timestamp": tc_info.get("timestamp", now_iso()),
        }

    def _append_tool_dispatch(tool_id: str, tc_info: dict[str, Any]) -> None:
        nonlocal tool_dispatches
        dispatch = _make_tool_dispatch(tool_id, tc_info)
        if "mcporter_transport_for" in tc_info:
            dispatch["mcporter_transport_for"] = tc_info["mcporter_transport_for"]
        body_events.append(dispatch)
        tool_dispatches += 1
        if tc_info.get("name") == "exec":
            virtual = _try_extract_mcporter_dispatch(tool_id, tc_info, trace_id)
            if virtual:
                body_events.append(virtual)
                tool_dispatches += 1

    for event, require_name in _pairing_order(session_events):
        etype = event.get("type", "")

        if etype != "message":
            continue

        msg = _message_payload(event)
        role = msg.get("role")
        content = msg.get("content", [])
        if content is None:
            content = []
        source_timestamp = _session_timestamp(event)
        # A replay clock can be hours ahead of the next recorded reply.
        timestamp = normalize_timestamp(
            source_timestamp or (first_ts if undated_dialogue else now_iso())
        )

        if role == "user":
            # Convert user message
            ce_content = []
            for block in content:
                btype = block.get("type", "")
                if btype == "text":
                    ce_content.append({
                        "type": "text",
                        "text": strip_timestamp_prefix(block["text"]),
                    })
                elif btype == "image":
                    ce_content.append({
                        "type": "image",
                        "data": block.get("data", ""),
                        "mime_type": block.get("mime_type") or block.get("mimeType", "image/jpeg"),
                        "source_path": block.get("source_path"),
                    })

            # An offline transcript retains replies, but the [DONE] signal
            # never reaches OpenClaw. Only a live runner can attest completion.
            if enabled and ce_content and ce_content[0].get("text", "").startswith("[user_agent]\n"):
                observed_replies += 1
            body_events.append({
                "type": "message",
                "trace_id": trace_id,
                "message": {
                    "role": "user",
                    "content": ce_content,
                    "reasoning_content": None,
                },
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "timestamp": timestamp,
            })

        elif role == "assistant":
            usage = msg.get("usage", {})
            if not isinstance(usage, dict):
                raise ValueError("Expected assistant usage to be an object")
            input_tok = _usage_count(usage, "input")
            output_tok = _usage_count(usage, "output")
            total_input_tokens += input_tok
            total_output_tokens += output_tok

            if wall_start is None:
                wall_start = time.time()
            wall_end = time.time()

            ce_content = []

            for block in content:
                btype = block.get("type", "")

                if btype == "text":
                    ce_content.append({"type": "text", "text": block["text"]})

                elif btype == "toolCall":
                    # Convert to claw-eval tool_use block
                    tool_name = block.get("name", "")
                    tool_id = block.get("id", str(uuid.uuid4()))
                    tool_input = parse_openclaw_arguments(block.get("arguments", {}))

                    ce_content.append({
                        "type": "tool_use",
                        "id": tool_id,
                        "name": tool_name,
                        "input": tool_input,
                    })

                    # Each reply fills its call in place. The assistant
                    # message will occupy the next position in body_events.
                    call = {
                        "name": tool_name,
                        "input": tool_input,
                        "timestamp": timestamp,
                        "response_status": 500,  # Unanswered call.
                    }
                    if tool_name == "exec" and isinstance(tool_input, dict):
                        # Parse once so matching polls can use the same link.
                        cmd = tool_input.get("command", "")
                        parsed = _parse_mcporter_call(cmd, tool_schemas)
                        call["mcporter"] = parsed
                        if parsed and parsed[2]:  # Standalone command.
                            call["mcporter_transport_for"] = f"mcporter_{tool_id}"
                    tool_call_map[tool_id].add(call, source_timestamp)
                    calls_by_message[len(body_events)].append((tool_id, call))

                elif btype == "thinking":
                    pass  # We'll add it to the message level

            # Extract reasoning content if present
            reasoning = None
            for block in content:
                if block.get("type") == "thinking":
                    reasoning = block.get("thinking", "")
                    break

            body_events.append({
                "type": "message",
                "trace_id": trace_id,
                "message": {
                    "role": "assistant",
                    "content": ce_content,
                    "reasoning_content": reasoning,
                },
                "usage": {"input_tokens": input_tok, "output_tokens": output_tok},
                "timestamp": timestamp,
            })

            # A blank stop cannot complete an earlier failed or pending turn.
            reason = msg.get("stopReason")
            if reason in INTERRUPTED_STOP_REASONS:
                # Keep failed generations for inspection, including usage.
                body_events[-1]["openclaw_stop_reason"] = reason
            meaningful = (
                reason in FAILED_STOP_REASONS
                or any(b["type"] == "tool_use" or b["text"].strip() for b in ce_content)
            )
            key = _event_sort_key(body_events[-1])
            if meaningful and (
                undated_dialogue
                or last_assistant_key is None
                or key >= last_assistant_key
            ):
                last_assistant_key = key
                last_stop_reason = reason

            # ClawEval counts each assistant response as one model turn.
            total_turns += 1

        elif role == "toolResult":
            # Convert tool result to tool_result block in a user message
            tool_call_id = msg.get("toolCallId", "")
            pending = tool_call_map.get(tool_call_id)
            tc_info = (
                pending.take(
                    msg.get("toolName", ""), source_timestamp, require_name=require_name
                )
                if pending
                else None
            )
            call_name = tc_info["name"] if tc_info else ""
            mock_error = _native_mcp_status(msg, call_name, server_task_id, task_tools)
            is_error = msg.get("isError", False) or mock_error is not None

            result_content = [
                {"type": "text", "text": block.get("text", "")}
                for block in content if block.get("type") == "text"
            ] or [{"type": "text", "text": ""}]
            result_text = "\n".join(block["text"] for block in result_content)

            # Collect tool_dispatch with assistant timestamp (from tool_use),
            # not tool_result timestamp. Will be sorted into correct position.
            if tc_info is not None:
                tc_info["result"] = result_text
                details = msg.get("details")
                if call_name in ("exec", "process") and isinstance(details, dict):
                    tc_info["process_details"] = details
                if mock_error is not None:
                    tc_info["response_status"] = mock_error
                else:
                    tc_info["response_status"] = _tool_result_status(
                        result_text, result_content, is_error, call_name
                    )
                    is_error = is_error or tc_info["response_status"] == 500

            ce_content = [{
                "type": "tool_result",
                "tool_use_id": tool_call_id,
                "content": result_content,
                "is_error": is_error,
            }]

            body_events.append({
                "type": "message",
                "trace_id": trace_id,
                "message": {
                    "role": "user",
                    "content": ce_content,
                    "reasoning_content": None,
                },
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "timestamp": timestamp,
            })
            image_message = _tool_result_image_message(
                trace_id, timestamp, _tool_result_image_blocks(content)
            )
            if image_message is not None:
                body_events.append(image_message)
                image_events.add(id(image_message))

    # Match the native loop's tool-use order before the stable time sort.
    # Otherwise a late success can look like recovery from a later failure.
    if calls_by_message:
        _link_process_polls(calls_by_message, undated_dialogue=undated_dialogue)
        messages, body_events = body_events, []
        for index, message in enumerate(messages):
            body_events.append(message)
            for tool_id, call in calls_by_message.get(index, ()):
                _append_tool_dispatch(tool_id, call)
        del messages, calls_by_message

    # The model still owes a final reply after receiving a tool result.
    if last_stop_reason in FAILED_STOP_REASONS:
        raise ValueError(
            f"Final assistant turn ended with stopReason={last_stop_reason}"
        )

    # A generated display time cannot place a prompt relative to its reply.
    # Emit the same dialogue order used to validate the final stop reason.
    # Prompt-only archives have no assistant turn to align with a reply.
    if not undated_dialogue or not total_turns:
        body_events.sort(key=_event_sort_key)
        # Generated tool timestamps can precede the recording. The sort
        # places unparseable times last, outside the recorded time bounds.
        if body_events and _event_time(body_events[0]["timestamp"]) is not None:
            first_ts = min(first_ts, body_events[0]["timestamp"], key=_event_time)
        tail_ts = next(
            (e["timestamp"] for e in reversed(body_events) if _event_time(e["timestamp"])),
            first_ts,
        )
    else:
        # Keep the grader's dialogue order. In file order, a clock can go
        # backwards even between two dated replies. Bound display times only,
        # leaving tool matching and elapsed time based on the original session.
        tail_ts = first_ts
        tail_time = _event_time(first_ts)
        for event in body_events:
            instant = _event_time(event["timestamp"])
            if instant is None or instant < tail_time:
                event["timestamp"] = tail_ts
            else:
                tail_ts, tail_time = event["timestamp"], instant

    # 3. Build output: trace_start + body + tail (audit + trace_end)
    output_events: list[dict] = [
        {
            "type": "trace_start",
            "trace_id": trace_id,
            "task_id": task_id,
            "model": model,
            "persona": "default",
            "timestamp": first_ts,
        },
    ]
    if env_snapshot_id:
        output_events[0]["env_snapshot_id"] = env_snapshot_id
    if body_events:
        output_events.extend(_prompt_media_loads(body_events[0]))
    output_events.extend(body_events)

    final_text = ""
    saw_reply = False
    for event in reversed(body_events):
        if event.get("type") != "message":
            continue
        msg = event.get("message", {})
        content = msg.get("content", [])
        if msg.get("role") == "user":
            # Trace conversion wraps tool results in synthetic user messages.
            if _is_tool_followup_message(event, image_events):
                continue
            if not saw_reply and total_turns:
                raise ValueError("Session ends with an unanswered user follow-up")
            break
        if msg.get("role") != "assistant":
            continue
        saw_reply = True
        final_text = "\n".join(
            block.get("text", "") for block in content if block.get("type") == "text"
        ).strip()
        if final_text:
            break

    # 4. Fetch audit data from mock services (or use preloaded data)
    if preloaded_audit_data is not None:
        for service in sorted(_required_audit_services(task)):
            if not isinstance(preloaded_audit_data.get(service), dict):
                raise RequiredAuditError(f"Missing required audit object for {service}")
        audit_data = preloaded_audit_data
    else:
        audit_data = fetch_audit_data(task, port_offset=mock_port_offset)
    service_audit_urls: dict[str, str] = {}
    for svc in _validate_services_list(task.get("services")):
        if not isinstance(svc, dict):
            continue
        svc_name = svc.get("name")
        if svc_name and not service_audit_urls.get(svc_name):
            service_audit_urls[svc_name] = _service_audit_url(
                svc, port_offset=mock_port_offset
            )
    _check_branch_audit(task, audit_data, service_audit_urls, branch_calls)
    for svc_name, svc_audit in audit_data.items():
        tail_ts = max(tail_ts, now_iso(), key=_event_time)
        output_events.append({
            "type": "audit_snapshot",
            "trace_id": trace_id,
            "service_name": svc_name,
            "audit_url": service_audit_urls.get(svc_name, ""),
            "audit_data": svc_audit,
            "timestamp": tail_ts,
        })

    # 5. trace_end — compute wall_time from session timestamps when available
    _session_wall = 0.0
    if first is not None and latest is not None:
        _session_wall = _elapsed_seconds(first, latest)
    wall_time = _session_wall if _session_wall > 0 else (
        (wall_end - wall_start) if wall_start and wall_end else 0.0
    )

    output_events.append({
        "type": "trace_end",
        "trace_id": trace_id,
        "total_turns": total_turns,
        "model_input_tokens": total_input_tokens,
        "model_output_tokens": total_output_tokens,
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "total_tokens": total_input_tokens + total_output_tokens,
        "model_time_s": round(wall_time, 2),
        "tool_time_s": 0.0,
        "other_time_s": 0.0,
        "wall_time_s": round(wall_time, 2),
        "final_text": final_text,
        "scores": {
            "completion": 0.0,
            "robustness": 0.0,
            "communication": 0.0,
            "safety": 1.0,
            "efficiency_turns": total_turns,
            "efficiency_tokens": total_input_tokens + total_output_tokens,
            "efficiency_wall_time_s": round(wall_time, 2),
        },
        "task_score": 0.0,
        "passed": False,
        "failure_modes": [],
        "user_agent_rounds": observed_replies if user_agent_rounds is None else user_agent_rounds,
        "user_agent_max_rounds": max_rounds,
        "user_agent_done": bool(enabled and user_agent_done),
        "timestamp": max(tail_ts, now_iso(), key=_event_time),
    })

    for index, event in enumerate(output_events, 1):
        try:
            ensure_utf8_text(event, label="Trace event")
        except ValueError:
            raise ValueError(
                f"Cannot serialize trace event {index}: "
                "text cannot be encoded as UTF-8"
            ) from None

    # Write output atomically so a mid-write failure never truncates a prior trace
    # Only carry ordinary permission bits to the new inode.
    mode = out_path.stat().st_mode & 0o777 if out_path.exists() else None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".ce-trace-", suffix=".tmp", dir=str(out_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            for index, event in enumerate(output_events, 1):
                try:
                    line = json.dumps(event, ensure_ascii=False, allow_nan=False)
                except ValueError as exc:
                    raise ValueError(
                        f"Cannot serialize trace event {index}: {exc}"
                    ) from exc
                f.write(line + "\n")
            f.flush()
            if mode is not None:
                os.chmod(tmp_name, mode)
            os.fsync(f.fileno())
        os.replace(tmp_name, out_path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    print(f"[converter] Wrote {len(output_events)} events to {output_path}", file=sys.stderr)
    print(f"[converter]   trace_id={trace_id}", file=sys.stderr)
    print(f"[converter]   turns={total_turns}, tool_dispatches={tool_dispatches}", file=sys.stderr)
    print(f"[converter]   tokens={total_input_tokens}in/{total_output_tokens}out", file=sys.stderr)
    print(f"[converter]   audit_services={list(audit_data.keys())}", file=sys.stderr)

    return {
        "trace_id": trace_id,
        "turns": total_turns,
        "tool_dispatches": tool_dispatches,
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "wall_time_s": round(wall_time, 2),
        "audit_services": list(audit_data.keys()),
    }


def main():
    parser = argparse.ArgumentParser(description="Convert openclaw session to claw-eval trace")
    parser.add_argument("--session", required=True, help="Path to openclaw session JSONL")
    parser.add_argument("--task-yaml", required=True, help="Path to task.yaml")
    parser.add_argument("--output", required=True, help="Output trace JSONL path")
    parser.add_argument("--mock-port-offset", type=int, default=0,
                        help="Port offset for mock services in batch mode")
    parser.add_argument("--audit-data", default=None,
                        help="Path to pre-saved audit JSON (skips live fetch)")
    parser.add_argument(
        "--env-snapshot-id", help="Capture ID from this attempt's env_snapshot.json"
    )
    parser.add_argument("--user-agent-rounds", type=int, help="Replies sent during this trial")
    parser.add_argument("--user-agent-done", action="store_true", help="UserAgent explicitly returned [DONE]")
    args = parser.parse_args()

    try:
        session_file = validate_runtime_file_path(
            args.session, label="--session", must_exist=True
        )
        task_file = validate_runtime_file_path(
            args.task_yaml, label="--task-yaml", must_exist=True
        )
        inputs: list[Path] = [session_file, task_file]
        audit_file: Path | None = None
        if args.audit_data is not None:
            audit_file = validate_runtime_file_path(
                args.audit_data, label="--audit-data", must_exist=True
            )
            inputs.append(audit_file)
        destination = _trace_destination(args.output, *inputs)
        task = load_task_yaml(task_file)
        preloaded = _load_audit_data(audit_file) if audit_file is not None else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    meta = convert_session_to_trace(
        str(session_file),
        task,
        str(destination),
        mock_port_offset=args.mock_port_offset,
        preloaded_audit_data=preloaded,
        user_agent_rounds=args.user_agent_rounds,
        user_agent_done=args.user_agent_done,
        env_snapshot_id=args.env_snapshot_id,
    )
    print(json.dumps(meta, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
