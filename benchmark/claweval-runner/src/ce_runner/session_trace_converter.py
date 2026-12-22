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
import json
import os
import re
import shlex
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    print("pyyaml required: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

try:
    import httpx
except ImportError:
    print("httpx required: pip install httpx", file=sys.stderr)
    sys.exit(1)


if __package__:
    from .mcp_mock_services import _shift_url
else:  # Also support running session_trace_converter.py directly.
    from mcp_mock_services import _shift_url


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_timestamp(ts: str) -> str:
    """Normalize timestamp format: convert 'Z' suffix to '+00:00'."""
    if ts and ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return ts


def _session_timestamp(event: dict) -> str:
    ts = event.get("timestamp")
    if not ts and isinstance(event.get("message"), dict):
        ts = event["message"].get("timestamp")
    return ts if isinstance(ts, str) else ""


_ISO_TIME_AND_TZ_RE = re.compile(
    r"^\d{4}(?:-\d{2}-\d{2}|\d{4}|-?W\d{2}-?\d)[^\d]([^Zz+-]+)"
)
_ZERO_FRACTION = Decimal(0)
_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _event_time(ts: str) -> tuple[datetime, Decimal] | None:
    """Return a full-precision UTC ordering key for an ISO timestamp.

    Offset-free timestamps are interpreted as UTC, independent of the host.
    Retains arbitrary fractional-second digits beyond datetime's microsecond
    truncation so sub-microsecond instants never collapse into ties.
    """
    if not ts:
        return None
    normalized = normalize_timestamp(ts)
    try:
        instant = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    frac = _ZERO_FRACTION
    match = _ISO_TIME_AND_TZ_RE.match(normalized)
    if match is not None:
        time_part = match.group(1)
        sep_idx = time_part.find(".")
        if sep_idx == -1:
            sep_idx = time_part.find(",")
        if sep_idx != -1:
            frac = Decimal("0." + time_part[sep_idx + 1 :])
    elif instant.microsecond:
        frac = Decimal(instant.microsecond) / Decimal(1_000_000)

    try:
        if instant.tzinfo is not None:
            offset = instant.utcoffset() or timedelta(0)
            whole_offset = timedelta(days=offset.days, seconds=offset.seconds)
            utc_whole = instant.replace(microsecond=0, tzinfo=timezone.utc) - whole_offset
            if offset.microseconds:
                frac -= Decimal(offset.microseconds) / Decimal(1_000_000)
                if frac < 0:
                    utc_whole -= timedelta(seconds=1)
                    frac += Decimal(1)
        else:
            utc_whole = instant.replace(microsecond=0, tzinfo=timezone.utc)
    except OverflowError:
        return None
    return utc_whole, frac


def _event_sort_key(event: dict) -> tuple[int, datetime, Decimal]:
    """Order timed events by full-precision UTC instant, untimed events last."""
    instant = _event_time(event["timestamp"])
    if instant is None:
        return (1, _MIN_UTC, _ZERO_FRACTION)
    return (0, instant[0], instant[1])


def _pairing_order(events: list[dict]) -> Iterator[dict]:
    """Delay a result row only when its unique call demonstrably ran first."""
    calls: dict[str, int | None] = {}
    replies: set[str] = set()
    for index, event in enumerate(events):
        if event.get("type") != "message":
            continue
        message = event.get("message", {})
        if message.get("role") == "toolResult":
            key = message.get("toolCallId")
            if key in replies:
                calls[key] = None
            replies.add(key)
        elif message.get("role") == "assistant":
            for block in message.get("content", []):
                if block.get("type") == "toolCall" and (key := block.get("id")):
                    # Preserve file order for ambiguous or reused IDs.
                    calls[key] = index if key not in calls else None

    deferred: dict[int, list[dict]] = {}
    for index, event in enumerate(events):
        message = event.get("message")
        if (
            event.get("type") == "message"
            and isinstance(message, dict)
            and message.get("role") == "toolResult"
        ):
            call = calls.get(message.get("toolCallId"))
            if call is not None and call > index:
                start = _event_time(_session_timestamp(events[call]))
                end = _event_time(_session_timestamp(event))
                if start is not None and end is not None and start < end:
                    deferred.setdefault(call, []).append(event)
                    continue
        yield event
        yield from deferred.pop(index, ())


def _elapsed_seconds(
    start: tuple[datetime, Decimal],
    end: tuple[datetime, Decimal],
) -> float:
    """Return elapsed seconds between two full-precision UTC keys."""
    whole_delta = end[0] - start[0]
    whole_seconds = whole_delta.days * 86400 + whole_delta.seconds
    return float(Decimal(whole_seconds) + end[1] - start[1])


_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2} GMT[+-]\d+\]\s*"
)


def strip_timestamp_prefix(text: str) -> str:
    """Strip openclaw's timestamp prefix from user message text.

    openclaw CLI prepends a timestamp like ``[Wed 2026-05-27 11:09 GMT+8] ``
    to user messages.  This breaks the claw-eval grader's ``_split_phases``
    method, which looks for ``[user_agent]`` at position 0 to identify the
    clarification phase.  Stripping the prefix restores compatibility.
    """
    return _TIMESTAMP_PREFIX_RE.sub("", text)


def load_task_yaml(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Task YAML must be a mapping: {path}")
    return data


def _service_audit_url(svc: dict, port_offset: int = 0) -> str:
    """Derive a service's audit endpoint URL from its reset_endpoint."""
    reset_ep = svc.get("reset_endpoint")
    if not isinstance(reset_ep, str) or not reset_ep:
        return ""
    audit_url = reset_ep.rsplit("/reset", 1)[0] + "/audit"
    return _shift_url(audit_url, port_offset)


class RequiredAuditError(RuntimeError):
    """A mock service could not provide evidence for a required action."""


def fetch_audit_data(task: dict, port_offset: int = 0) -> dict[str, dict]:
    """Fetch audit data from all mock services declared in task.yaml.

    When running in batch mode, mock services are started with port offsets
    (e.g. port 9100 → 9100 + offset).  Pass the same *port_offset* here so
    the converter hits the correct audit endpoint. Raise RequiredAuditError
    when a live request fails for a service with a required action.
    """
    # ExpectedAction.required defaults to True in claw-eval. A service can
    # supply evidence for both optional and required actions.
    required = {
        action["service"]
        for action in task.get("expected_actions") or []
        if isinstance(action, dict)
        and isinstance(action.get("service"), str)
        and action.get("required", True)
    }
    audit_data = {}
    services = task.get("services") or []

    for svc in services:
        if not isinstance(svc, dict):
            continue
        svc_name = svc.get("name")
        audit_url = _service_audit_url(svc, port_offset=port_offset)
        if not svc_name or not audit_url:
            continue
        try:
            resp = httpx.get(audit_url, timeout=10)
            resp.raise_for_status()
            snapshot = resp.json()
        except Exception as e:
            if svc_name in required:
                reason = (
                    f"HTTP {e.response.status_code}"
                    if isinstance(e, httpx.HTTPStatusError)
                    else type(e).__name__
                )
                raise RequiredAuditError(f"audit {svc_name} failed ({reason})") from e
            print(
                f"[converter] WARN: Failed to fetch audit from {audit_url}: {e}",
                file=sys.stderr,
            )
            continue

        if svc_name in required and not isinstance(snapshot, dict):
            raise RequiredAuditError(f"audit {svc_name} expected a JSON object")
        audit_data[svc_name] = snapshot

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


def _mock_error_status(details: Any, call_name: str) -> int | None:
    """OpenClaw records MCP errors in details even when isError is false."""
    if not isinstance(details, dict) or details.get("status") != "error":
        return None
    server = details.get("mcpServer")
    tool = details.get("mcpTool")
    if (
        not isinstance(server, str)
        or not server.startswith("ce-mock-")
        or not isinstance(tool, str)
        or call_name != f"{server}__{tool}"
    ):
        return None
    data = details.get("structuredContent")
    status = data.get("clawEvalStatus") if isinstance(data, dict) else None
    return status if isinstance(status, int) and 400 <= status < 600 else 500


def derive_response_status(response_body: Any, is_error: bool) -> int:
    """Derive the HTTP response status for a tool_dispatch event.

    Openclaw's is_error flag does not reflect HTTP status codes: an MCP tool
    that "successfully" returns a body is marked is_error=False even when the
    underlying mock service responded with an HTTP error (e.g. FastAPI 422 on
    missing fields). To avoid recording such failures as 200, inspect the
    response body for a FastAPI validation-error structure and report 422.

    Falls back to the original is_error-based logic (500 if is_error else 200)
    when the body cannot be parsed or does not look like a validation error.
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
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return 500 if is_error else 200


def _audit_status_buckets(audit_data: dict | None) -> dict[str, list[dict]]:
    """Group native MCP audit calls that carry an HTTP status by tool name."""
    buckets: dict[str, list[dict]] = {}
    if not isinstance(audit_data, dict):
        return buckets
    for service_audit in audit_data.values():
        if not isinstance(service_audit, dict):
            continue
        calls = service_audit.get("calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            tool = call.get("tool")
            status = call.get("status")
            if not isinstance(tool, str) or not tool:
                continue
            if isinstance(status, bool) or not isinstance(status, int):
                continue
            if not 100 <= status <= 599:
                continue
            buckets.setdefault(tool, []).append(call)
    return buckets


def _response_values_match(dispatch_body: Any, audit_body: Any) -> bool:
    """Compare JSON text from a session with the parsed audit response."""
    if isinstance(dispatch_body, str):
        try:
            dispatch_body = json.loads(dispatch_body)
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return dispatch_body == audit_body


def _apply_audit_statuses(body_events: list[dict], audit_data: dict | None) -> None:
    """Use native bridge audit status without changing agent-visible text."""
    buckets = _audit_status_buckets(audit_data)
    for event in body_events:
        if event.get("type") != "tool_dispatch":
            continue
        candidates = buckets.get(event.get("tool_name"))
        if not candidates:
            continue
        request = event.get("request_body")
        response = event.get("response_body")
        match_index = next(
            (
                index
                for index, call in enumerate(candidates)
                if call.get("request_body") == request
                and _response_values_match(response, call.get("response_body"))
            ),
            None,
        )
        if match_index is None:
            continue
        event["response_status"] = candidates.pop(match_index)["status"]


def _parse_mcporter_call(command: str, task_tools: set[str]) -> tuple[str, dict[str, str]] | None:
    """Recognize supported mcporter calls and retain shell argument boundaries."""
    if not isinstance(command, str):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None

    separators = {";", "&&", "||", "|", "&", "(", ")", ">", ">>", "<"}
    command_boundaries = {";", "&&", "||", "|", "&", "("}
    arguments: list[str] = []
    for index, token in enumerate(tokens[:-1]):
        if (
            token.rsplit("/", 1)[-1] == "mcporter"
            and tokens[index + 1] == "call"
            and (index == 0 or tokens[index - 1] in command_boundaries)
        ):
            for argument in tokens[index + 2:]:
                if argument in separators:
                    break
                arguments.append(argument)
            break
    if arguments[:1] == ["--config"]:
        arguments = arguments[2:]
    if not arguments:
        return None

    first_arg, *parameters = arguments
    if first_arg in task_tools:
        tool_name = first_arg
    elif first_arg.startswith("claw-eval-") and "." in first_arg:
        tool_name = first_arg.split(".", 1)[1]
    elif first_arg.startswith("claw-eval-") and parameters:
        tool_name, *parameters = parameters
    else:
        return None
    if tool_name not in task_tools:
        return None

    input_params = dict(part.split(":", 1) for part in parameters if ":" in part)
    return tool_name, input_params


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


def _trace_destination(output: Path, *inputs: str) -> Path:
    """Follow output symlinks, but never publish a trace over its own inputs."""
    target = output.resolve()
    if target.exists():
        if not target.is_file():
            raise ValueError(f"Expected a regular trace output file: {output}")
        for source in inputs:
            if target.samefile(source):
                raise ValueError(f"Trace output would overwrite input: {source}")
    return target


def convert_session_to_trace(
    session_path: str,
    task: dict,
    output_path: str,
    mock_port_offset: int = 0,
    preloaded_audit_data: dict | None = None,
    *,
    user_agent_rounds: int | None = None,
    user_agent_done: bool = False,
) -> dict:
    """Convert an openclaw session JSONL to claw-eval trace JSONL.

    When *preloaded_audit_data* is provided (a dict keyed by service name),
    it is used directly instead of fetching from live mock services.  This
    prevents cross-trial audit contamination when mock services have already
    been reset by a subsequent trial.

    Returns metadata about the conversion.
    """
    out_path = _trace_destination(Path(output_path), session_path)
    trace_id = str(uuid.uuid4())
    task_id = task.get("task_id", "unknown")
    model = "openclaw"

    # Read session events
    session_events = []
    with open(session_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Normalize once for message conversion and final_text extraction.
                message = event.get("message")
                if isinstance(message, dict) and isinstance(message.get("content"), str):
                    text = message["content"]
                    message["content"] = [{"type": "text", "text": text}] if text else []
                session_events.append(event)

    # 1. Use the same time bounds for trace_start and elapsed time.
    first_ts = now_iso()
    first = latest = None
    for event in session_events:
        ts = _session_timestamp(event)
        instant = _event_time(ts)
        if instant is None:
            continue
        if first is None or instant < first:
            first = instant
            first_ts = normalize_timestamp(ts)
        if latest is None or instant > latest:
            latest = instant

    # 2. Convert messages — collect into body_events, sort by timestamp later
    # Track tool calls for tool_dispatch events
    tool_call_map = {}  # tool_call_id -> tool_call_info
    tool_dispatches = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_turns = 0
    dialogue = task.get("user_agent") or {}
    enabled = isinstance(dialogue, dict) and dialogue.get("enabled", False)
    max_rounds = dialogue.get("max_rounds", 8) if enabled else 0
    if user_agent_rounds is not None and not 0 <= user_agent_rounds <= max_rounds:
        raise ValueError("UserAgent reply count outside the task's round limit")
    observed_replies = 0
    wall_start = None
    wall_end = None

    body_events = []      # messages + tool_dispatches — will be sorted by timestamp

    task_tools = {name for tool in task.get("tools", []) if isinstance(name := tool.get("name"), str)}
    endpoint_urls = {}
    for endpoint in task.get("tool_endpoints", []):
        url = endpoint.get("url", "")
        if isinstance(url, str):
            url = _shift_url(url, mock_port_offset)
        endpoint_urls.setdefault(endpoint.get("tool_name"), url)

    # --- mcporter extraction helper ---
    def _try_extract_mcporter_dispatch(
        tool_call_id: str, tc_info: dict, trace_id: str,
    ) -> dict | None:
        """If an exec call uses mcporter, return a virtual tool_dispatch for the actual tool."""
        cmd = tc_info.get("input", {}).get("command", "")
        parsed = _parse_mcporter_call(cmd, task_tools)
        if parsed is None:
            return None
        tool_name, input_params = parsed

        # Build virtual tool_dispatch
        endpoint_url = endpoint_urls.get(tool_name, "")

        result_body = tc_info.get("result", "")
        status = tc_info["response_status"]
        # mcporter emits diagnostics on their own lines. JSON result fields
        # can contain the same text without indicating a failed call.
        # splitlines() also splits Unicode separators inside valid JSON strings.
        if status == 200:
            lines = result_body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            if any(line.lstrip().startswith("Error:") for line in lines):
                status = 500

        return {
            "type": "tool_dispatch",
            "trace_id": trace_id,
            "tool_use_id": f"mcporter_{tool_call_id}",
            "tool_name": tool_name,
            "endpoint_url": endpoint_url,
            "request_body": input_params,
            "response_status": status,
            "response_body": result_body,
            "latency_ms": 0.0,
            "timestamp": tc_info.get("timestamp", now_iso()),
        }

    def _make_tool_dispatch(tool_id: str, tc_info: dict):
        """Build a tool_dispatch event from tool_call_map entry."""
        raw_name = tc_info["name"]
        if "__" in raw_name:
            tool_name = raw_name.split("__", 1)[1]
        else:
            tool_name = raw_name

        endpoint_url = endpoint_urls.get(tool_name, "") if tool_name in task_tools else ""

        return {
            "type": "tool_dispatch",
            "trace_id": trace_id,
            "tool_use_id": tool_id,
            "tool_name": tool_name,
            "endpoint_url": endpoint_url,
            "request_body": tc_info.get("input", {}),
            "response_status": tc_info["response_status"],
            "response_body": tc_info.get("result", ""),
            "latency_ms": 0.0,
            "timestamp": tc_info.get("timestamp", now_iso()),
        }

    def _append_tool_dispatch(tool_id: str, tc_info: dict[str, Any]) -> None:
        nonlocal tool_dispatches
        body_events.append(_make_tool_dispatch(tool_id, tc_info))
        tool_dispatches += 1
        if tc_info.get("name") == "exec":
            virtual = _try_extract_mcporter_dispatch(tool_id, tc_info, trace_id)
            if virtual:
                body_events.append(virtual)
                tool_dispatches += 1

    for event in _pairing_order(session_events):
        etype = event.get("type", "")

        if etype != "message":
            continue

        msg = event.get("message", {})
        role = msg.get("role")
        content = msg.get("content", [])
        timestamp = normalize_timestamp(_session_timestamp(event) or now_iso())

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
            stop_reason = msg.get("stopReason", "")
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

                    # Track for tool_dispatch — timestamp from assistant message
                    tool_call_map[tool_id] = {
                        "name": tool_name,
                        "input": tool_input,
                        "timestamp": timestamp,
                        "response_status": 500,  # Unanswered calls count as failures.
                    }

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

            # ClawEval counts each assistant response as one model turn.
            total_turns += 1

        elif role == "toolResult":
            # Convert tool result to tool_result block in a user message
            tool_call_id = msg.get("toolCallId", "")
            call_name = tool_call_map.get(tool_call_id, {}).get("name", "")
            mock_error = _mock_error_status(msg.get("details"), call_name)
            is_error = msg.get("isError", False) or mock_error is not None

            result_content = [
                {"type": "text", "text": block.get("text", "")}
                for block in content if block.get("type") == "text"
            ] or [{"type": "text", "text": ""}]
            result_text = "\n".join(block["text"] for block in result_content)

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

            # Collect tool_dispatch with assistant timestamp (from tool_use),
            # not tool_result timestamp. Will be sorted into correct position.
            tc_info = tool_call_map.pop(tool_call_id, None)
            if tc_info is not None:
                tc_info["result"] = result_text
                # A single block is the joined body. For multiple blocks a
                # validation error can be in one block or span several.
                if mock_error is not None:
                    tc_info["response_status"] = mock_error
                elif len(result_content) > 1 and any(
                    derive_response_status(block["text"], is_error) == 422
                    for block in result_content
                ):
                    tc_info["response_status"] = 422
                else:
                    tc_info["response_status"] = derive_response_status(
                        result_text, is_error
                    )
                _append_tool_dispatch(tool_call_id, tc_info)

    for tool_call_id, tc_info in tool_call_map.items():
        _append_tool_dispatch(tool_call_id, tc_info)

    # Sort body events by timestamp (stable sort preserves original order for ties)
    # Keep unparseable events in source order after the timed events.
    body_events.sort(key=_event_sort_key)

    # 3. Build output: trace_start + sorted body + tail (audit + trace_end)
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
    output_events.extend(body_events)

    # A session can arrive out of order. Use the same chronology as the trace.
    final_text = ""
    for event in reversed(body_events):
        if event.get("type") != "message":
            continue
        msg = event.get("message", {})
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", [])
        final_text = "\n".join(
            block.get("text", "") for block in content if block.get("type") == "text"
        ).strip()
        if final_text:
            break

    # 4. Fetch audit data from mock services (or use preloaded data)
    if preloaded_audit_data is not None:
        audit_data = preloaded_audit_data
    else:
        audit_data = fetch_audit_data(task, port_offset=mock_port_offset)
    _apply_audit_statuses(body_events, audit_data)
    service_audit_urls: dict[str, str] = {}
    for svc in task.get("services") or []:
        if not isinstance(svc, dict):
            continue
        svc_name = svc.get("name")
        if svc_name and not service_audit_urls.get(svc_name):
            service_audit_urls[svc_name] = _service_audit_url(
                svc, port_offset=mock_port_offset
            )
    for svc_name, svc_audit in audit_data.items():
        output_events.append({
            "type": "audit_snapshot",
            "trace_id": trace_id,
            "service_name": svc_name,
            "audit_url": service_audit_urls.get(svc_name, ""),
            "audit_data": svc_audit,
            "timestamp": now_iso(),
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
        "timestamp": now_iso(),
    })

    # Write output atomically so a mid-write failure never truncates a prior trace
    # Only carry ordinary permission bits to the new inode.
    mode = out_path.stat().st_mode & 0o777 if out_path.exists() else None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.", suffix=".tmp", dir=str(out_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            for event in output_events:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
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
    parser.add_argument("--user-agent-rounds", type=int, help="Replies sent during this trial")
    parser.add_argument("--user-agent-done", action="store_true", help="UserAgent explicitly returned [DONE]")
    args = parser.parse_args()

    inputs = [args.task_yaml]
    if args.audit_data:
        inputs.append(args.audit_data)
    try:
        destination = _trace_destination(Path(args.output), args.session, *inputs)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    task = load_task_yaml(args.task_yaml)
    preloaded = None
    if args.audit_data:
        with open(args.audit_data, encoding="utf-8") as f:
            preloaded = json.load(f)
        if not isinstance(preloaded, dict):
            raise ValueError(f"Audit data JSON must be an object: {args.audit_data}")
    meta = convert_session_to_trace(args.session, task, str(destination),
                                     mock_port_offset=args.mock_port_offset,
                                     preloaded_audit_data=preloaded,
                                     user_agent_rounds=args.user_agent_rounds,
                                     user_agent_done=args.user_agent_done)
    print(json.dumps(meta, indent=2))


if __name__ == "__main__":
    main()
