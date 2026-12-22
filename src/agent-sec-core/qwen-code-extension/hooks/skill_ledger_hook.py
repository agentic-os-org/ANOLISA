#!/usr/bin/env python3
"""Enforce Skill Ledger exposure decisions for managed Qwen Code skills.

The hook is intentionally fail-open. It protects model-triggered ``skill``
tool calls for managed project and user Qwen skills, while unsupported,
unmanaged, ambiguous, or inaccessible sources continue without a Qwen
permission override.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from hook_config import env_flag_enabled, env_hook_policy, normalize_hook_policy
from trace_context import trace_context, with_trace_context

_TOOL_NAME = "skill"
_CHECK_TIMEOUT_SECONDS = 5
_INIT_TIMEOUT_SECONDS = 3
_LOOKUP_TIMEOUT_SECONDS = 1.5  # Keep lookup, init and show within the hook deadline.
_DEFAULT_POLICY = "ask"
_HOOK_ENABLED = env_flag_enabled("SKILL_LEDGER_HOOK_ENABLED", True)
_LEDGER_STATUSES = frozenset({"pass", "none", "drifted", "warn", "deny", "tampered"})
_LOOKUP_DIAGNOSTICS = frozenset(
    {
        "ambiguous_same_level",
        "inaccessible_skill_root",
        "invalid_cwd",
        "invalid_qwen_home",
        "invalid_skill_name",
        "model_invocation_disabled",
        "skill_disabled_by_settings",
        "skill_lookup_limit",
        "skill_visibility_unknown",
        "unsupported_or_unresolved",
    }
)
_CANDIDATE_DIAGNOSTICS = frozenset(
    {
        "invalid_skill_candidate",
        "skill_file_outside_skill_root",
        "skill_frontmatter_limit",
        "symlink_outside_skill_root",
    }
)


def _noop() -> str:
    """Return an empty Qwen HookOutput without overriding host permissions."""
    return json.dumps({})


def _system_message(reason: str) -> str:
    """Return a visible warning without approving the tool call."""
    return json.dumps({"systemMessage": reason}, ensure_ascii=False)


def _permission_decision(decision: str, reason: str) -> str:
    """Return an official Qwen PreToolUse permission decision."""
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        },
        ensure_ascii=False,
    )


def _diagnostic(
    code: str,
    input_data: dict[str, Any],
    *,
    skill_name: str | None = None,
    status: str | None = None,
    detail: str | None = None,
) -> None:
    """Write one structured, session-correlated diagnostic to stderr."""
    payload: dict[str, str] = {
        "event": "skill_ledger_hook",
        "code": code,
        **trace_context(input_data),
    }
    if skill_name:
        payload["skill_name"] = skill_name
    if status:
        payload["status"] = status
    if detail:
        payload["detail"] = detail
    print(
        "qwen-skill-ledger-hook: "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        file=sys.stderr,
    )


def _read_policy(input_data: dict[str, Any]) -> str:
    """Return the configured Skill Ledger mode, defaulting invalid values to ask."""
    raw = os.environ.get("SKILL_LEDGER_MODE")
    policy = env_hook_policy("SKILL_LEDGER_MODE", _DEFAULT_POLICY)
    if "SKILL_LEDGER_MODE" in os.environ and normalize_hook_policy(raw, "") == "":
        _diagnostic(
            "invalid_policy", input_data, detail="invalid SKILL_LEDGER_MODE; using ask"
        )
    return policy


def _resolve_skill_dir(
    skill_name: str, cwd: str, input_data: dict[str, Any]
) -> Path | None:
    """Ask Rust for the selected, model-visible Qwen skill directory."""
    try:
        result = subprocess.run(
            [
                "agent-sec-cli",
                "skill-ledger",
                "resolve-qwen-skill",
                f"--cwd={cwd}",
                "--",
                skill_name,
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=_LOOKUP_TIMEOUT_SECONDS,
        )
        response = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        response = None
    if isinstance(response, dict):
        diagnostics = response.get("diagnostics")
        if isinstance(diagnostics, list):
            for code in sorted(_CANDIDATE_DIAGNOSTICS):
                if code in diagnostics:
                    _diagnostic(code, input_data, skill_name=skill_name)
        status = response.get("status")
        if status == "matched":
            directory = response.get("directory")
            if isinstance(directory, str) and (path := Path(directory)).is_absolute():
                return path
        elif isinstance(status, str) and status in _LOOKUP_DIAGNOSTICS:
            _diagnostic(status, input_data, skill_name=skill_name)
            return None
    _diagnostic("skill_lookup_failed", input_data, skill_name=skill_name)
    return None


def _ensure_keys(input_data: dict[str, Any], skill_name: str) -> bool:
    """Ask the daemon to initialize missing trust without scanning Skills."""
    command = with_trace_context(
        ["agent-sec-cli", "skill-ledger", "init", "--no-baseline"],
        input_data,
    )
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=_INIT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _diagnostic(
            "key_init_failed",
            input_data,
            skill_name=skill_name,
            detail=type(exc).__name__,
        )
        return False
    if result.returncode != 0:
        _diagnostic(
            "key_init_failed",
            input_data,
            skill_name=skill_name,
            detail=f"exit_code={result.returncode}",
        )
        return False
    return True


def _show_skill(
    skill_dir: Path,
    input_data: dict[str, Any],
    skill_name: str,
) -> dict[str, Any] | None:
    """Return a validated Skill Ledger show response, or None on failure."""
    command = with_trace_context(
        ["agent-sec-cli", "skill-ledger", "show", str(skill_dir)],
        input_data,
    )
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=_CHECK_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _diagnostic(
            "show_failed",
            input_data,
            skill_name=skill_name,
            detail=type(exc).__name__,
        )
        return None
    if result.returncode != 0:
        _diagnostic(
            "show_failed",
            input_data,
            skill_name=skill_name,
            detail=f"exit_code={result.returncode}",
        )
        return None
    try:
        summary = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        _diagnostic("invalid_show_json", input_data, skill_name=skill_name)
        return None
    if not isinstance(summary, dict):
        _diagnostic("invalid_show_result", input_data, skill_name=skill_name)
        return None
    return summary


def _format_qwen(
    summary: dict[str, Any],
    skill_name: str,
    policy: str,
    input_data: dict[str, Any],
) -> str:
    """Map a managed Skill Ledger exposure message to Qwen HookOutput."""
    # ``skill-ledger show`` marks only unmanaged results explicitly. Managed
    # results omit the field, while accepting ``True`` keeps the hook compatible
    # with callers that already provide an explicit marker.
    if summary.get("status") == "error":
        _diagnostic("show_failed", input_data, skill_name=skill_name)
        return _noop()
    managed = summary.get("managed")
    if managed is False:
        _diagnostic("unmanaged", input_data, skill_name=skill_name)
        return _noop()
    if managed is not None and managed is not True:
        _diagnostic("invalid_managed", input_data, skill_name=skill_name)
        return _noop()

    status_value = summary.get("latestStatus")
    if not isinstance(status_value, str) or status_value not in _LEDGER_STATUSES:
        _diagnostic("unknown_status", input_data, skill_name=skill_name)
        return _noop()

    if "message" not in summary:
        _diagnostic(
            "missing_exposure_message",
            input_data,
            skill_name=skill_name,
            status=status_value,
        )
        return _noop()
    message = summary["message"]
    if message is None or (isinstance(message, str) and not message.strip()):
        return _noop()
    if not isinstance(message, str):
        _diagnostic(
            "invalid_exposure_message",
            input_data,
            skill_name=skill_name,
            status=status_value,
        )
        return _noop()

    reason = f"Skill Ledger [{status_value}] for '{skill_name}': {message.strip()}"
    if policy in {"debug", "observe"}:
        _diagnostic(
            "exposure_warning",
            input_data,
            skill_name=skill_name,
            status=status_value,
            detail=message.strip(),
        )
        return _noop()
    if policy == "warn":
        return _system_message(reason)
    if policy == "block":
        return _permission_decision("deny", reason)
    return _permission_decision("ask", reason)


def main() -> None:
    """Read one Qwen HookInput and emit one fail-open HookOutput."""
    if not _HOOK_ENABLED:
        print(_noop())
        return
    try:
        input_data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, ValueError):
        print(_noop())
        return
    if not isinstance(input_data, dict):
        print(_noop())
        return

    try:
        if input_data.get("hook_event_name") != "PreToolUse":
            print(_noop())
            return
        if input_data.get("tool_name") != _TOOL_NAME:
            print(_noop())
            return

        tool_input = input_data.get("tool_input")
        if not isinstance(tool_input, dict):
            _diagnostic("invalid_tool_input", input_data)
            print(_noop())
            return
        skill_name_value = tool_input.get("skill")
        if not isinstance(skill_name_value, str) or not skill_name_value.strip():
            _diagnostic("invalid_skill_name", input_data)
            print(_noop())
            return
        skill_name = skill_name_value.strip()

        cwd = input_data.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            _diagnostic("invalid_cwd", input_data, skill_name=skill_name)
            print(_noop())
            return

        skill_dir = _resolve_skill_dir(skill_name, cwd, input_data)
        if skill_dir is None:
            print(_noop())
            return

        policy = _read_policy(input_data)
        if not _ensure_keys(input_data, skill_name):
            print(_noop())
            return
        summary = _show_skill(skill_dir, input_data, skill_name)
        if summary is None:
            print(_noop())
            return
        print(_format_qwen(summary, skill_name, policy, input_data))
    except Exception as exc:
        _diagnostic(
            "unexpected_error",
            input_data,
            detail=type(exc).__name__,
        )
        print(_noop())


if __name__ == "__main__":
    main()
