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

"""MCP server bridging sandbox tools (Bash, Read, Write, etc.) to a Docker container.

Exposes sandbox tools as MCP tools and routes each call to the container's
HTTP API. Used by openclaw agent to interact with sandbox containers.

Usage:
    python3 mcp_sandbox_tools.py \
        --sandbox-url http://localhost:32778 \
        --task-yaml /path/to/task.yaml
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
import ipaddress
import json
import math
import os
import stat
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from mcp.types import ImageContent, TextContent

if __package__:
    from .json_validation import loads_for_rewrite
    from .worker_paths import has_control_chars, validate_file_path
else:  # Also support running mcp_sandbox_tools.py directly.
    from json_validation import loads_for_rewrite
    from worker_paths import (  # type: ignore[no-redef]
        has_control_chars,
        validate_file_path,
    )

try:
    import httpx
except ImportError:
    print("httpx required: pip install httpx", file=sys.stderr)
    sys.exit(1)


# Sandbox tool name -> container HTTP path
_PATH_MAP = {
    "Bash": "/exec",
    "Read": "/read",
    "Write": "/write",
    "Edit": "/edit",
    "Glob": "/glob",
    "Grep": "/grep",
    "BrowserScreenshot": "/screenshot",
    "ReadMedia": "/read_media",
    "Download": "/download",
}


def _translate_payload(tool_name: str, params: Mapping) -> dict:
    """Translate MCP tool parameters to container HTTP API parameters."""
    payload = dict(params)
    if tool_name == "Bash":
        if "timeout" in payload:
            raw_timeout = payload.pop("timeout")
            timeout_ms = _positive_finite_number(raw_timeout)
            if timeout_ms is not None:
                if isinstance(raw_timeout, int):
                    timeout_s = (raw_timeout + 999) // 1000
                else:
                    timeout_s = math.ceil(timeout_ms / 1000.0)
                payload["timeout_seconds"] = min(_MAX_TOOL_TIMEOUT_S, max(1, timeout_s))
        payload.pop("description", None)
        payload.pop("run_in_background", None)
    elif tool_name in ("Read", "Write", "Edit", "ReadMedia", "Download"):
        if "file_path" in payload:
            payload["path"] = payload.pop("file_path")
    elif tool_name == "Grep":
        # Pass through as-is; container API accepts same param names
        pass
    return payload


_DEFAULT_HTTP_TIMEOUT_S = 120.0
_HTTP_TIMEOUT_GRACE_S = 30.0
_MAX_TOOL_TIMEOUT_S = 3600
_MAX_HTTP_TIMEOUT_S = float(_MAX_TOOL_TIMEOUT_S) + _HTTP_TIMEOUT_GRACE_S
_MAX_ERROR_BODY_CHARS = 300
_MAX_ERROR_SNIPPET_BYTES = 4096
_MIN_TCP_PORT = 1
_MAX_TCP_PORT = 65535


def _finite_number(value: object) -> float | None:
    """Return value as a finite float, rejecting booleans and NaN/inf."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            return None
        if math.isfinite(number):
            return number
    return None


def _positive_finite_number(value: object) -> float | None:
    """Return value as a positive finite float, rejecting booleans and NaN/inf."""
    number = _finite_number(value)
    if number is not None and number > 0:
        return number
    return None


def _clamp_http_timeout(raw_timeout: float) -> float:
    """Clamp an HTTP timeout into ``[_DEFAULT_HTTP_TIMEOUT_S, _MAX_HTTP_TIMEOUT_S]``."""
    if not math.isfinite(raw_timeout):
        return _MAX_HTTP_TIMEOUT_S
    return min(_MAX_HTTP_TIMEOUT_S, max(_DEFAULT_HTTP_TIMEOUT_S, raw_timeout))


def _request_timeout_seconds(tool_name: str, payload: dict) -> float:
    """Compute a bounded HTTP client timeout with grace above execution timeouts."""
    if tool_name == "Bash":
        timeout_seconds = _positive_finite_number(payload.get("timeout_seconds"))
        if timeout_seconds is not None:
            return _clamp_http_timeout(timeout_seconds + _HTTP_TIMEOUT_GRACE_S)
    elif tool_name == "BrowserScreenshot":
        wait_seconds = _positive_finite_number(payload.get("wait_seconds"))
        frame_count = _positive_finite_number(payload.get("frame_count"))
        if wait_seconds is not None and frame_count is not None:
            return _clamp_http_timeout(
                wait_seconds * frame_count + _HTTP_TIMEOUT_GRACE_S
            )
    return _DEFAULT_HTTP_TIMEOUT_S


_LOST_REPLY_ERRORS = (httpx.RemoteProtocolError, ConnectionResetError)
_TRANSIENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    ConnectionRefusedError,
    *_LOST_REPLY_ERRORS,
)
# Screenshot navigates a page and can execute its scripts. Download only reads
# a file from the sandbox. New tools must opt in to replay after delivery.
_REPLAYABLE_TOOLS = frozenset({"Read", "ReadMedia", "Glob", "Grep", "Download"})

_MAX_RETRIES = 2
_BACKOFF_SECONDS = (1, 2)


def _validate_sandbox_url(raw_url: object) -> str:
    """Validate and normalize a sandbox container HTTP(S) base URL."""
    if not isinstance(raw_url, str):
        raise ValueError(
            f"sandbox_url must be a string, got {type(raw_url).__name__}"
        )
    if not raw_url or has_control_chars(raw_url) or any(ch.isspace() for ch in raw_url):
        raise ValueError(
            "sandbox_url must be a non-empty URL without whitespace or control characters"
        )
    if "?" in raw_url or "#" in raw_url:
        raise ValueError("sandbox_url must not contain a query string or fragment")
    try:
        parts = urlsplit(raw_url)
    except ValueError as exc:
        raise ValueError(f"Invalid sandbox_url: {exc}") from exc
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError(
            f"sandbox_url must use http or https scheme, got {parts.scheme!r}"
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("sandbox_url must not contain userinfo credentials")
    if (
        not parts.netloc
        or not parts.hostname
        or "\\" in parts.netloc
        or parts.netloc.endswith(":")
    ):
        raise ValueError(f"sandbox_url must include a valid host: {raw_url!r}")
    if parts.netloc.startswith("["):
        try:
            ipaddress.IPv6Address(parts.hostname)
        except ValueError as exc:
            raise ValueError(
                f"Invalid IPv6 host in sandbox_url {raw_url!r}: {exc}"
            ) from exc
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in sandbox_url {raw_url!r}: {exc}") from exc
    if port is not None and not (_MIN_TCP_PORT <= port <= _MAX_TCP_PORT):
        raise ValueError(
            f"sandbox_url port {port} is outside {_MIN_TCP_PORT}..{_MAX_TCP_PORT}"
        )
    return raw_url.rstrip("/")


def _is_loopback_url(url: str) -> bool:
    """Return True when *url* targets a loopback host (including RFC 6761 *.localhost)."""
    try:
        raw_host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if not raw_host:
        return False
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if host == "localhost":
        return True
    if host.endswith(".localhost"):
        return not host.startswith(".") and ".." not in host
    try:
        addr = ipaddress.ip_address(raw_host)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return False


def _bounded_error_snippet(
    resp: object, max_chars: int = _MAX_ERROR_BODY_CHARS
) -> str:
    """Extract a bounded text snippet from a non-JSON response without decoding huge bodies."""
    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray, memoryview)):
        bounded = bytes(raw_content[:_MAX_ERROR_SNIPPET_BYTES])
        encoding = getattr(resp, "charset_encoding", None)
        if not isinstance(encoding, str) or not encoding:
            raw_enc = getattr(resp, "encoding", None)
            encoding = raw_enc if isinstance(raw_enc, str) and raw_enc else "utf-8"
        try:
            decoded = bounded.decode(encoding, errors="replace")
        except LookupError:
            decoded = bounded.decode("utf-8", errors="replace")
        return decoded.strip()[:max_chars]
    raw_text = getattr(resp, "text", None)
    if isinstance(raw_text, str):
        return raw_text[:_MAX_ERROR_SNIPPET_BYTES].strip()[:max_chars]
    return ""


def _call_container(sandbox_url: str, tool_name: str, params: dict) -> str:
    """Call the container HTTP API and return JSON response.

    Retry connection setup with exponential backoff within a bounded
    wall-clock deadline. After a lost reply only repeat requests that
    cannot change the sandbox.
    """
    try:
        normalized_url = _validate_sandbox_url(sandbox_url)
    except ValueError as exc:
        return json.dumps({"error": f"Invalid sandbox URL: {exc}"})

    path = _PATH_MAP.get(tool_name)
    if not path:
        return json.dumps({"error": f"Unknown sandbox tool: {tool_name}"})

    if not isinstance(params, Mapping):
        return json.dumps(
            {
                "error": (
                    f"Invalid container payload for {tool_name}: "
                    f"params must be a mapping, got {type(params).__name__}"
                )
            }
        )

    endpoint = f"{normalized_url}{path}"
    payload = _translate_payload(tool_name, params)
    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        return json.dumps(
            {"error": f"Invalid container payload for {tool_name}: {exc}"}
        )

    http_timeout = _request_timeout_seconds(tool_name, payload)
    trust_env = not _is_loopback_url(endpoint)
    deadline = time.monotonic() + http_timeout

    last_error: Exception | None = None
    budget_exhausted = False
    for attempt in range(_MAX_RETRIES + 1):
        if attempt == 0:
            attempt_timeout = http_timeout
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                budget_exhausted = True
                break
            attempt_timeout = min(http_timeout, remaining)

        try:
            with httpx.Client(timeout=attempt_timeout, trust_env=trust_env) as client:
                resp = client.post(endpoint, json=payload)
                try:
                    body = loads_for_rewrite(resp.content)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    snippet = _bounded_error_snippet(resp)
                    return json.dumps(
                        {
                            "error": (
                                f"Container returned non-JSON response "
                                f"(HTTP {resp.status_code}): {snippet}"
                            )
                        }
                    )
                except (ValueError, RecursionError) as exc:
                    return json.dumps({
                        "error": (
                            f"Invalid container JSON (HTTP {resp.status_code}): {exc}"
                        )
                    })
                if not (200 <= resp.status_code < 300):
                    if isinstance(body, dict) and body.get("error"):
                        return json.dumps(body, ensure_ascii=False, indent=2)
                    return json.dumps(
                        {
                            "error": f"Container returned HTTP {resp.status_code}",
                            "status_code": resp.status_code,
                            "detail": body,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                return json.dumps(body, ensure_ascii=False, indent=2)
        except _TRANSIENT_ERRORS as e:
            if isinstance(e, _LOST_REPLY_ERRORS) and tool_name not in _REPLAYABLE_TOOLS:
                return json.dumps(
                    {
                        "error": (
                            f"Lost the container response to {tool_name}. The operation "
                            "may have completed. Check the result before retrying."
                        )
                    }
                )
            last_error = e
            if attempt < _MAX_RETRIES:
                remaining = deadline - time.monotonic()
                wait = _BACKOFF_SECONDS[attempt]
                if remaining <= 0 or remaining <= wait:
                    budget_exhausted = True
                    break
                print(
                    f"[mcp-sandbox] transient error on {tool_name} "
                    f"(attempt {attempt + 1}/{_MAX_RETRIES + 1}): {e}; "
                    f"retrying in {wait}s",
                    file=sys.stderr,
                )
                time.sleep(wait)
        except Exception as e:
            return json.dumps({"error": f"Container call failed: {e}"})

    if budget_exhausted:
        return json.dumps(
            {
                "error": (
                    f"Container call failed: wall-clock timeout budget "
                    f"({http_timeout:g}s) exhausted: {last_error}"
                )
            }
        )
    return json.dumps({"error": f"Container call failed after retries: {last_error}"})


def _frame_image(frame: dict) -> ImageContent | None:
    """Keep a malformed frame from failing the entire MCP result."""
    data = frame.get("image_b64")
    if not isinstance(data, str) or not data:
        return None
    mime = frame.get("mime_type")
    if mime is None or mime == "":
        mime = "image/png"
    if not isinstance(mime, str):
        return None
    return ImageContent(type="image", data=data, mimeType=mime)


def _build_media_result(raw: str) -> list | None:
    """Parse a container JSON response and split it into ImageContent + TextContent.

    Returns ``None`` if the JSON cannot be parsed, indicates an error, or has no
    extractable image frames -- caller should fall back to plain text in that case.

    For successful media responses we:
      - emit one MCP ``ImageContent`` per ``frames[*].image_b64`` (using the frame's
        ``mime_type`` if provided, else ``image/png``);
      - strip ``image_b64`` from the text summary so we only keep light metadata
        (index, timestamp, mime_type, frame_count, ...).
    """
    try:
        data = loads_for_rewrite(raw)
    except (ValueError, TypeError, RecursionError):
        return None

    if not isinstance(data, dict):
        return None
    # Treat explicit error responses as plain text so the model still sees the cause.
    if data.get("error") or data.get("status") == "error":
        return None

    frames = data.get("frames")
    if not isinstance(frames, list) or not frames:
        return None

    image_blocks: list = []
    summary_frames: list = []
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        image = _frame_image(frame)
        if image is not None:
            image_blocks.append(image)
        summary_frames.append({k: v for k, v in frame.items() if k != "image_b64"})

    if not image_blocks:
        return None

    summary = {k: v for k, v in data.items() if k != "frames"}
    summary["frame_count"] = len(summary_frames)
    summary["frames"] = summary_frames

    text_block = TextContent(
        type="text",
        text=json.dumps(summary, ensure_ascii=False, indent=2),
    )
    return [*image_blocks, text_block]


# Safety cap to avoid token blow-up when auto-aligning the sampling window.
_MAX_SAFE_FRAMES = 120


def _align_max_frames(max_frames: int, fps: float, start_time: float,
                      end_time: float | None) -> int:
    """Raise ``max_frames`` so sampling spreads across the requested window.

    Only applies when ``end_time`` is given and the requested window needs more
    frames than ``max_frames`` to be covered at ``fps``. Auto-expansion is
    capped at ``_MAX_SAFE_FRAMES`` without shrinking an explicit caller limit.
    """
    if isinstance(max_frames, bool) or not isinstance(max_frames, int):
        return max_frames
    fps_val = _positive_finite_number(fps)
    start_val = _finite_number(start_time)
    end_val = _finite_number(end_time) if end_time is not None else None
    if fps_val is None or start_val is None or end_val is None:
        return max_frames
    span = end_val - start_val
    if not math.isfinite(span) or span <= 0:
        return max_frames
    raw_needed = span * fps_val
    if not math.isfinite(raw_needed):
        return max(max_frames, _MAX_SAFE_FRAMES)
    needed = math.ceil(raw_needed)
    if needed <= max_frames:
        return max_frames
    return min(needed, max(max_frames, _MAX_SAFE_FRAMES))


def _coverage_warning(raw: str, requested_end_time: float | None,
                      max_frames: int, fps: float) -> str | None:
    """Return a truncation warning when frames don't reach ``requested_end_time``.

    Detects the "frame window silently truncated" case: when the caller asked for
    a window up to ``requested_end_time`` but the container stopped early after
    hitting ``max_frames``. Returns ``None`` when no truncation is detected or the
    response can't be inspected.
    """
    end_val = _finite_number(requested_end_time) if requested_end_time is not None else None
    if end_val is None:
        return None
    if isinstance(max_frames, bool) or not isinstance(max_frames, int) or max_frames <= 0:
        return None
    try:
        data = loads_for_rewrite(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("error") or data.get("status") == "error":
        return None

    frames = data.get("frames")
    if not isinstance(frames, list) or not frames:
        return None
    if len(frames) < max_frames:
        return None

    timestamps: list[float] = []
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        ts = _finite_number(frame.get("timestamp_s"))
        if ts is not None:
            timestamps.append(ts)
    if not timestamps:
        return None

    first_ts = min(timestamps)
    last_ts = max(timestamps)
    fps_val = _positive_finite_number(fps)
    tol = 1.5
    if fps_val is not None:
        try:
            candidate_tol = 1.0 / fps_val
        except (OverflowError, ZeroDivisionError):
            candidate_tol = float("inf")
        if math.isfinite(candidate_tol):
            tol = candidate_tol
    if last_ts >= end_val - tol:
        return None

    return (
        f"WARNING: max_frames ({max_frames}) limit reached. "
        f"Actual coverage {first_ts}-{last_ts}s, but you requested up to "
        f"{end_val}s. Increase max_frames or narrow the time window "
        f"to cover the full range."
    )


def _format_browser_screenshot_result(raw: str) -> list:
    """Format a BrowserScreenshot container response as MCP content blocks."""
    try:
        data = loads_for_rewrite(raw)
    except (ValueError, TypeError, RecursionError):
        return [TextContent(type="text", text=raw)]

    if not isinstance(data, dict):
        return [TextContent(type="text", text=raw)]
    if data.get("error") or data.get("status") == "error":
        return [TextContent(type="text", text=raw)]

    result: list = []
    text_parts = []
    if data.get("url"):
        text_parts.append(f"URL: {data['url']}")
    if data.get("title"):
        text_parts.append(f"Title: {data['title']}")
    if data.get("body_text"):
        text_parts.append(f"Page text:\n{data['body_text']}")
    if text_parts:
        result.append(TextContent(type="text", text="\n\n".join(text_parts)))

    frames = data.get("frames")
    if isinstance(frames, list):
        for frame in frames:
            if not isinstance(frame, dict):
                continue
            image = _frame_image(frame)
            if image is not None:
                result.append(image)

    return result if result else [TextContent(type="text", text=raw)]


def _validate_sandbox_task_yaml(value: object, *, label: str = "--task-yaml") -> Path:
    """Validate and expand an optional sandbox task YAML path."""
    if isinstance(value, (str, os.PathLike)) and has_control_chars(
        os.fsdecode(os.fspath(value))
    ):
        raise ValueError(f"{label} must not contain control characters")
    return validate_file_path(value, label=label, must_exist=False)


def _resolve_sandbox_task_id(task_yaml: str | os.PathLike[str] | None) -> str:
    """Resolve the sandbox MCP server task_id suffix from an optional task YAML."""
    if task_yaml is None:
        return "sandbox"
    validated = _validate_sandbox_task_yaml(task_yaml, label="--task-yaml")
    if not os.path.lexists(validated):
        return "sandbox"
    try:
        target_st = os.stat(validated)
    except FileNotFoundError as exc:
        raise ValueError(f"--task-yaml is a broken symlink: {validated}") from exc
    except OSError as exc:
        raise ValueError(f"Invalid --task-yaml {validated}: {exc}") from exc
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"--task-yaml must be a regular file: {validated}")
    try:
        import yaml  # type: ignore[import-untyped]

        if __package__:
            from .yaml_validation import load_yaml_unique
        else:
            from yaml_validation import load_yaml_unique

        with open(validated, encoding="utf-8-sig") as f:
            task_data = load_yaml_unique(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"Failed to read --task-yaml {validated}: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(
            f"Failed to read --task-yaml {validated}: YAML nesting is too deep"
        ) from exc
    if not isinstance(task_data, dict):
        raise ValueError(f"--task-yaml must contain a YAML mapping: {validated}")
    raw_id = task_data.get("task_id")
    if not isinstance(raw_id, str):
        return "sandbox"
    if has_control_chars(raw_id) or any(ch in "\u2028\u2029" for ch in raw_id):
        raise ValueError(
            f"--task-yaml task_id must not contain control characters: {validated}"
        )
    stripped = raw_id.strip()
    if not stripped:
        return "sandbox"
    if any(ch.isspace() for ch in stripped):
        raise ValueError(
            f"--task-yaml task_id must not contain whitespace: {validated}"
        )
    return stripped


def main():
    def _sandbox_url_arg(value: str) -> str:
        try:
            return _validate_sandbox_url(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    def _task_yaml_arg(value: str) -> str:
        try:
            return str(_validate_sandbox_task_yaml(value, label="--task-yaml"))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox-url", required=True, type=_sandbox_url_arg,
                        help="Sandbox container HTTP URL (e.g. http://localhost:32778)")
    parser.add_argument("--task-yaml", type=_task_yaml_arg, default=None,
                        help="Path to task.yaml (for context in MCP server name)")
    args = parser.parse_args()

    sandbox_url = args.sandbox_url

    # Derive task ID for MCP server naming
    try:
        task_id = _resolve_sandbox_task_id(args.task_yaml)
    except ValueError as exc:
        parser.error(str(exc))

    print(f"[mcp-sandbox] Starting MCP sandbox bridge", file=sys.stderr)
    print(f"[mcp-sandbox] Container URL: {sandbox_url}", file=sys.stderr)
    print(f"[mcp-sandbox] Task: {task_id}", file=sys.stderr)

    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP(
        name=f"claw-eval-sandbox-{task_id}",
        instructions=(
            f"Sandbox tools for task {task_id}. "
            f"Use these tools to execute commands, read/write files, and search "
            f"within the sandbox environment."
        ),
    )

    # --- Bash tool ---
    @mcp.tool(
        name="Bash",
        description="Execute a bash command in the sandbox container and return its output.",
    )
    async def bash(command: str, description: str = "", timeout: int = 120000) -> str:
        return await asyncio.to_thread(
            _call_container,
            sandbox_url,
            "Bash",
            {
                "command": command,
                "description": description,
                "timeout": timeout,
            },
        )

    # --- Read tool ---
    @mcp.tool(
        name="Read",
        description="Read a file from the sandbox filesystem. Returns file content.",
    )
    async def read(file_path: str, offset: int = 0, limit: int = 0):
        params: dict = {"file_path": file_path}
        if offset:
            params["offset"] = offset
        if limit:
            params["limit"] = limit
        raw = await asyncio.to_thread(_call_container, sandbox_url, "Read", params)
        # If the container returned image/PDF frames (image_b64), surface them
        # as ImageContent so the model can actually see the pixels.
        media = _build_media_result(raw)
        if media is not None:
            return media
        return raw

    # --- Write tool ---
    @mcp.tool(
        name="Write",
        description="Write content to a file in the sandbox. Creates parent directories if needed.",
    )
    async def write(file_path: str, content: str) -> str:
        return await asyncio.to_thread(
            _call_container,
            sandbox_url,
            "Write",
            {
                "file_path": file_path,
                "content": content,
            },
        )

    # --- Edit tool ---
    @mcp.tool(
        name="Edit",
        description="Perform exact string replacement in a file in the sandbox.",
    )
    async def edit(file_path: str, old_string: str, new_string: str,
                   replace_all: bool = False) -> str:
        return await asyncio.to_thread(
            _call_container,
            sandbox_url,
            "Edit",
            {
                "file_path": file_path,
                "old_string": old_string,
                "new_string": new_string,
                "replace_all": replace_all,
            },
        )

    # --- Glob tool ---
    @mcp.tool(
        name="Glob",
        description="Find files matching a glob pattern in the sandbox.",
    )
    async def glob(pattern: str, path: str = "/workspace") -> str:
        return await asyncio.to_thread(
            _call_container,
            sandbox_url,
            "Glob",
            {
                "pattern": pattern,
                "path": path,
            },
        )

    # --- Grep tool ---
    @mcp.tool(
        name="Grep",
        description="Search for a regex pattern in files within the sandbox.",
    )
    async def grep(pattern: str, path: str = "/workspace",
                   glob: str = "", output_mode: str = "files_with_matches",
                   case_insensitive: bool = False) -> str:
        params = {"pattern": pattern, "path": path, "output_mode": output_mode}
        if glob:
            params["glob"] = glob
        if case_insensitive:
            params["case_insensitive"] = case_insensitive
        return await asyncio.to_thread(_call_container, sandbox_url, "Grep", params)

    # --- BrowserScreenshot tool ---
    @mcp.tool(
        name="BrowserScreenshot",
        description=(
            "Capture screenshots of a web page over time. "
            "Opens the URL in a headless browser, then takes multiple screenshots "
            "at regular intervals to show animation progress. "
            "Use this to preview and verify your generated web pages and animations."
        ),
    )
    async def browser_screenshot(
        url: str,
        wait_seconds: float = 2.0,
        frame_count: int = 4,
    ):
        raw = await asyncio.to_thread(
            _call_container,
            sandbox_url,
            "BrowserScreenshot",
            {
                "url": url,
                "wait_seconds": wait_seconds,
                "frame_count": frame_count,
            },
        )
        return _format_browser_screenshot_result(raw)

    # --- ReadMedia tool ---
    @mcp.tool(
        name="ReadMedia",
        description=(
            "Read and preview a media file (image, video, or PDF). "
            "Extracts frames at specified intervals for videos. "
            "Renders pages as images for PDFs. "
            "Returns metadata and base64-encoded frame images."
        ),
    )
    async def read_media(
        path: str,
        media_type: str = "auto",
        max_frames: int = 8,
        fps: float = 1.0,
        start_time: float = 0.0,
        end_time: float | None = None,
        screen_size: str | None = None,
    ):
        # Align sampling to the requested window so frames spread across the
        # full range instead of bunching at the start (capped for token safety).
        effective_max_frames = _align_max_frames(
            max_frames, fps, start_time, end_time)
        params: dict = {
            "path": path,
            "media_type": media_type,
            "max_frames": effective_max_frames,
            "fps": fps,
            "start_time": start_time,
        }
        if end_time is not None:
            params["end_time"] = end_time
        if screen_size is not None:
            params["screen_size"] = screen_size
        raw = await asyncio.to_thread(_call_container, sandbox_url, "ReadMedia", params)
        # Detect a silently-truncated frame window so the agent doesn't assume
        # it scanned the whole requested range.
        warning = _coverage_warning(raw, end_time, effective_max_frames, fps)
        # Wrap frames as ImageContent so vision models actually see the pixels;
        # fall back to the raw text on error / missing-frame responses.
        media = _build_media_result(raw)
        if media is not None:
            if warning and media and isinstance(media[-1], TextContent):
                media[-1] = TextContent(
                    type="text",
                    text=f"{warning}\n\n{media[-1].text}",
                )
            return media
        if warning:
            return f"{warning}\n\n{raw}"
        return raw

    # --- Download tool ---
    @mcp.tool(
        name="Download",
        description=(
            "Download a file as binary (base64-encoded). "
            "Use for retrieving generated files (mp4, gif, html, etc.)."
        ),
    )
    async def download(
        path: str,
        max_bytes: int = 50_000_000,
    ) -> str:
        return await asyncio.to_thread(
            _call_container,
            sandbox_url,
            "Download",
            {
                "path": path,
                "max_bytes": max_bytes,
            },
        )

    print(f"[mcp-sandbox] MCP server running with {len(_PATH_MAP)} tools", file=sys.stderr)

    try:
        mcp.run()
    except Exception as e:
        print(f"[mcp-sandbox] Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
