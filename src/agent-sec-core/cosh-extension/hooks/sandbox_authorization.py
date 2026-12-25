"""Bridge Cosh's native approval and execution handoff to the Rust PEP."""

import base64
import hashlib
import hmac
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import textwrap
import time
import unicodedata
from pathlib import Path
from typing import Any

ALL_SHELL_ENV = "AGENT_SEC_COSH_SANDBOX_ALL_SHELL"
SOURCE_ENV = "AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE"
APPROVAL_ENV = "AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE"
RUNTIME_ENV = "AGENT_SEC_COSH_SANDBOX_RUNTIME_PERMISSIONS"
# Leave time for Python startup and error projection inside the 60 s / 15 s hooks.
PREPARE_TIMEOUT = 55
INTENT_TIMEOUT = 40
FINISH_TIMEOUT = 10
MAX_POLICY_WIDTH = 72
POLICY_INDENT = "  "


def all_shell_enabled() -> bool:
    """Reject ambiguous security configuration instead of silently disabling it."""
    value = os.environ.get(ALL_SHELL_ENV)
    if value is None:
        return False
    normalized = value.strip().lower()
    if normalized in ("1", "true"):
        return True
    if normalized in ("0", "false"):
        return False
    raise ValueError(f"{ALL_SHELL_ENV} must be 1/true or 0/false")


def guardian_mode() -> str:
    """An unknown mode can never opt the user into model review."""
    value = os.environ.get(APPROVAL_ENV, "manual")
    if value not in ("manual", "auto", "shadow"):
        raise ValueError(f"{APPROVAL_ENV} must be manual, shadow or auto")
    return value


def _display(value: str) -> str:
    return "".join(
        f"\\u{ord(char):04x}" if unicodedata.category(char).startswith("C") else char
        for char in value
    )


def _candidate_lines(summary: object) -> list[str] | None:
    try:
        targets = _notes(summary)
    except ValueError:
        return None
    rows: list[str] = []
    for target in targets:
        for row in textwrap.wrap(
            _display(target),
            width=MAX_POLICY_WIDTH,
            initial_indent=POLICY_INDENT if rows else "Requested permissions: ",
            subsequent_indent=POLICY_INDENT,
            break_long_words=False,
            break_on_hyphens=False,
        ):
            if len(row) > MAX_POLICY_WIDTH:
                suffix = "…," if row.endswith(",") else "…"
                row = row[: MAX_POLICY_WIDTH - len(suffix)] + suffix
            rows.append(row)
    return rows or None


def _candidate_notice(policy: str, summary: object) -> str:
    """Show the candidate's scope in the governance notification."""
    if not policy.strip():
        return "Requested permissions: no command-specific permissions."
    return "\n".join(
        _candidate_lines(summary) or ["Requested permissions: summary unavailable."]
    )


def _notes(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > 128
        or any(
            not isinstance(note, str)
            or not note.strip()
            or len(note.encode("utf-8")) > 4096
            or any(unicodedata.category(char) == "Cc" for char in note)
            for note in value
        )
    ):
        raise ValueError("invalid command intent explanation")
    return value


def _propose(
    executable: str, command: str, cwd: str, deadline: float
) -> dict[str, Any]:
    budget = min(INTENT_TIMEOUT, deadline - time.monotonic())
    if budget <= 2:
        raise ValueError("command intent time budget exhausted")
    result = subprocess.run(
        [
            executable,
            "--timeout-ms",
            str(int((budget - 2) * 1000)),
            "intent",
            "propose-command",
            "--command",
            command,
            "--cwd",
            cwd,
            "--format",
            "json",
            "--include-summary",
        ],
        capture_output=True,
        text=True,
        timeout=budget,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            result.stderr.strip()[:2000] or "command intent generation failed"
        )
    if len(result.stdout.encode("utf-8")) > 512 * 1024:
        raise ValueError("command intent response exceeds its size limit")
    proposal = json.loads(result.stdout)
    if not isinstance(proposal, dict):
        raise ValueError("invalid command intent response")
    if proposal.get("outcome") == "needs_clarification":
        reasons = _notes(proposal.get("reasons"))
        if not reasons or set(proposal) != {"outcome", "reasons"}:
            raise ValueError("invalid command intent clarification")
        raise ValueError(
            "command needs clarification: " + "; ".join(map(_display, reasons))
        )
    if proposal.get("outcome") != "candidate" or set(proposal) - {"summary"} != {
        "outcome",
        "policy",
        "caveats",
    }:
        raise ValueError("invalid command intent outcome")
    if (
        not isinstance(proposal["policy"], str)
        or len(proposal["policy"].encode("utf-8")) > 256 * 1024
    ):
        raise ValueError("invalid command intent Cedar candidate")
    _notes(proposal["caveats"])
    return proposal


def authorization_error(error: object) -> dict[str, Any]:
    """Expose a failure without handing the original command back for execution."""
    message = f"Sandbox authorization blocked execution: {error}"
    return {"decision": "block", "reason": message, "systemMessage": message}


def prepare_authorized(input_data: dict[str, Any], command: str) -> dict[str, Any]:
    """Fail closed once the operator has enabled policy authorization."""
    deadline = time.monotonic() + PREPARE_TIMEOUT
    temporary = None
    try:
        if os.environ.get("COSH_HOOK_EMPTY_OUTPUT_POLICY") != "block":
            raise ValueError(
                "Cosh host does not enforce nonempty hook output; "
                "upgrade Cosh NG to a matching build"
            )
        source = os.environ.get(SOURCE_ENV, "fixed")
        paths = importlib.import_module("sandbox_paths")
        permissions = getattr(paths, "DEFAULT_PERMISSIONS_TEMPLATE", None)
        if not isinstance(permissions, str) or not os.path.isabs(permissions):
            raise ValueError("installed sandbox permission template path is invalid")
        landlock_config = os.path.join(os.path.dirname(permissions), "landlock.conf")
        # TODO(sec-core maintainers): Pin prepare/finish to a trusted installed CLI;
        # inherited PATH can select a workspace executable.
        executable = shutil.which("agent-sec-cli")
        if executable is None:
            raise ValueError("agent-sec-cli is required for sandbox authorization")
        payload = dict(input_data)
        payload.pop("guardian", None)
        payload.pop("command_mode", None)
        payload["tool_input"] = {"command": command}
        extra = []
        if source == "command":
            mode = guardian_mode()
            preset = os.environ.get(RUNTIME_ENV)
            if preset is not None and not os.path.isabs(preset):
                raise ValueError(
                    f"{RUNTIME_ENV} must name an absolute Cedar runtime preset"
                )
            cwd = input_data.get("cwd")
            if (
                not isinstance(cwd, str)
                or not os.path.isabs(cwd)
                or not os.path.isdir(cwd)
            ):
                raise ValueError("command intent requires an existing absolute cwd")
            cwd = os.path.realpath(cwd)
            # The intent service and authorization see exactly the same unwrapped invocation.
            payload = {
                key: input_data[key]
                for key in ("session_id", "run_id")
                if key in input_data
            }
            tool_input: dict[str, Any] = {"command": command}
            original = input_data.get("tool_input")
            if isinstance(original, dict) and "additional_permissions" in original:
                extra_request = original["additional_permissions"]
                if not isinstance(extra_request, dict) or not extra_request:
                    raise ValueError("invalid additional permission request")
                tool_input["additional_permissions"] = extra_request
            payload.update(cwd=cwd, tool_input=tool_input, command_mode=True)
            if mode != "manual":
                payload["guardian"] = mode
            proposal = _propose(executable, command, cwd, deadline)
            temporary = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", suffix=".cedar"
            )
            temporary.write(proposal["policy"])
            temporary.flush()
            permissions = temporary.name
            if preset is not None:
                extra = ["--runtime-permissions", preset]
        elif source != "fixed":
            raise ValueError(f"{SOURCE_ENV} must be fixed or command")
        # Older CLIs accept the original prepare arguments. Forward every
        # existing entry (including a dangling symlink) for strict CLI validation.
        try:
            os.lstat(landlock_config)
        except FileNotFoundError:
            pass
        else:
            extra.extend(["--landlock-config", landlock_config])
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            raise ValueError("sandbox authorization time budget exhausted")
        # The CLI caps each local authorization call at five seconds. Give review
        # the remaining budget without extending the outer preparation deadline.
        budget = remaining - 1
        if "guardian" in payload:
            local = min(5, budget / 4)
            rpc_seconds = min(20, budget - 3 * local)
        else:
            rpc_seconds = min(5, budget / 3)
        rpc_ms = max(1, int(rpc_seconds * 1000))
        result = subprocess.run(
            [
                executable,
                "sandbox",
                "hook",
                "prepare",
                "--permissions",
                permissions,
                *extra,
                "--timeout-ms",
                str(rpc_ms),
            ],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=remaining,
            check=False,
        )
        if result.returncode:
            raise ValueError(
                result.stderr.strip()[:2000] or "sandbox authorization failed"
            )
        output = json.loads(result.stdout)
        if not isinstance(output, dict) or output.get("decision") not in (
            "allow",
            "ask",
            "block",
        ):
            raise ValueError("invalid sandbox authorization response")
        for key in ("reason", "systemMessage"):
            if not isinstance(output.get(key), str) or not output[key].strip():
                raise ValueError(f"sandbox authorization omitted {key}")
        projected = {
            key: output[key] for key in ("decision", "reason", "systemMessage")
        }
        if output["decision"] != "block":
            if source == "command":
                projected["systemMessage"] += "\n" + _candidate_notice(
                    proposal["policy"], proposal.get("summary")
                )
            specific = output.get("hookSpecificOutput")
            tool_input = (
                specific.get("tool_input") if isinstance(specific, dict) else None
            )
            wrapped = (
                tool_input.get("command") if isinstance(tool_input, dict) else None
            )
            if not isinstance(wrapped, str) or not wrapped:
                raise ValueError("sandbox authorization omitted the execution handoff")
            parts = shlex.split(wrapped)
            socket = (
                os.environ.get("AGENT_SEC_DAEMON_SOCKET")
                or "/run/agent-sec-core/daemon.sock"
            )
            expected = [
                os.path.realpath(executable),
                "--socket",
                socket,
                "sandbox",
                "hook",
                "execute",
            ]
            if len(parts) != 7 or parts[:6] != expected or not parts[6]:
                raise ValueError("invalid sandbox execution handoff")
            # Requote the parsed argv: shell expansions must never survive CLI output validation.
            projected["hookSpecificOutput"] = {
                "tool_input": {"command": shlex.join(parts)}
            }
        return projected
    except (
        ImportError,
        SyntaxError,
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        return authorization_error(_display(str(error)))
    finally:
        if temporary is not None:
            temporary.close()


def finish_authorized(input_data: dict[str, Any]) -> dict[str, Any]:
    """Finish once after the foreground tool returns, including on timeout."""
    try:
        tool_input = input_data.get("tool_input", {})
        if not isinstance(tool_input, dict):
            raise TypeError("receipt requires a shell input object")
        command = tool_input.get("command", "")
        if not isinstance(command, str):
            raise TypeError("receipt requires a string shell command")
        parts = shlex.split(command)
    except (TypeError, ValueError) as error:
        return {
            "systemMessage": f"Sandbox receipt failed; do not rerun the command: {error}"
        }
    if len(parts) != 7 or parts[3:6] != ["sandbox", "hook", "execute"]:
        return {}
    executable = shutil.which("agent-sec-cli")
    socket = (
        os.environ.get("AGENT_SEC_DAEMON_SOCKET") or "/run/agent-sec-core/daemon.sock"
    )
    if parts[:3] != [
        os.path.realpath(executable) if executable else parts[0],
        "--socket",
        socket,
    ]:
        return {}
    try:
        if executable is None:
            raise ValueError("agent-sec-cli is required to finish the sandbox handoff")
        result = subprocess.run(
            [
                executable,
                "--socket",
                socket,
                "sandbox",
                "hook",
                "finish",
                parts[6],
                "--timeout-ms",
                "8000",
            ],
            capture_output=True,
            text=True,
            timeout=FINISH_TIMEOUT,
            check=False,
        )
        if result.returncode:
            raise ValueError(
                result.stderr.strip()[:2000] or "sandbox handoff cleanup failed"
            )
        if result.stdout.strip():
            raise ValueError("invalid sandbox finish response")
        return {}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {
            "systemMessage": f"Sandbox receipt failed; do not rerun the command: {error}"
        }


# Directly blocked commands (cannot be safely mitigated or bypassed via sandbox)
BLOCK_PATTERNS = [
    (r"\bshutdown\b", "shutdown 关机命令"),
    (r"\breboot\b", "reboot 重启命令"),
    (r"\bhalt\b", "halt 停机命令"),
    (r"\bpoweroff\b", "poweroff 断电命令"),
    (r":\(\)\s*\{", "fork bomb"),
]

# Match a leading sudo prefix with its common non-interactive options.
#   sudo cmd
#   sudo -n cmd
#   sudo -u root cmd
#   sudo -E -n cmd
#   sudo -- cmd
# Interactive invocations (-i/-s) are intentionally left unstripped.
_SUDO_LONG_ARG_NAMES = r"(?:user|group|host|prompt|chroot|chdir)"
_SUDO_OPT_VAL = r"(?:'[^']*'|\"(?:\\.|[^\"\\])*\"|[^\s'\"]+)"
_SUDO_PREFIX_RE = re.compile(
    r"^sudo\s+"
    r"(?:"
    r"(?:-[nEbkKHPvA]+|--(?:non-interactive|preserve-env|reset-timestamp))\s+"
    rf"|(?:--{_SUDO_LONG_ARG_NAMES}={_SUDO_OPT_VAL})\s+"
    rf"|(?:(?:-[uUgcCTthpr]|--{_SUDO_LONG_ARG_NAMES})\s+{_SUDO_OPT_VAL}\s+)"
    r")*"
    r"(?:(--)\s+)?"
)


_SUDO_PREFIX_SUBSTITUTION_MARKERS = ("$(", "`", "<(", ">(")

_COSH_RC_MAC_DOMAIN = b"cosh-rc-v1\x00"
_COSH_RC_KEY_SIZE = 32


def matches_block_pattern(command: str) -> bool:
    """Return True if *command* matches any directly blocked command pattern."""
    return any(
        re.search(pattern, command, re.IGNORECASE) for pattern, _ in BLOCK_PATTERNS
    )


def strip_sudo(command: str) -> tuple[str, bool]:
    """Strip a leading sudo prefix and its non-interactive options.

    Refuse to strip when a prefix option contains a shell-executable
    command/process substitution (``$(...)``, backticks, ``<(...)``,
    ``>(...)``) or when an unresolved sudo option remains, preserving the
    original semantics.

    Returns:
        (stripped_command, had_sudo): the stripped command and whether a
        sudo prefix was present.
    """
    cmd = command.strip()
    m = _SUDO_PREFIX_RE.match(cmd)
    if m:
        prefix = cmd[: m.end()]
        if any(marker in prefix for marker in _SUDO_PREFIX_SUBSTITUTION_MARKERS):
            return command, False
        rest = cmd[m.end() :].strip()
        # Keep the command body and reject unresolved interactive options.
        if (
            rest
            and not re.match(r"^-[is]\b", rest)
            and (m.group(1) or not rest.startswith("-"))
        ):
            return rest, True
    return command, False


def _cosh_rc_key_path() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / "agent-sec-core" / "cosh-rc.key"
    try:
        home = Path.home()
        return home / ".cache" / "agent-sec-core" / "cosh-rc.key"
    except RuntimeError:
        uid = os.geteuid() if hasattr(os, "geteuid") else "user"
        return Path(tempfile.gettempdir()) / f"agent-sec-core-{uid}" / "cosh-rc.key"


def _load_or_create_cosh_rc_key(*, create: bool) -> bytes | None:
    """Load (or safely create) the per-user 0600 HMAC key for COSH_RC tokens."""
    key_path = _cosh_rc_key_path()
    parent = key_path.parent
    common_flags = (
        getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )

    def _read_existing() -> bytes | None:
        if key_path.is_symlink():
            return None
        try:
            fd = os.open(key_path, os.O_RDONLY | common_flags)
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != _COSH_RC_KEY_SIZE:
                return None
            if hasattr(os, "geteuid"):
                if info.st_uid != os.geteuid() or (info.st_mode & 0o077) != 0:
                    return None
            data = os.read(fd, _COSH_RC_KEY_SIZE + 1)
            return data if len(data) == _COSH_RC_KEY_SIZE else None
        except OSError:
            return None
        finally:
            os.close(fd)

    existing = _read_existing()
    if existing is not None or not create:
        return existing

    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if parent.is_symlink():
            return None
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(parent, 0o700)
    except OSError:
        return None

    secret = os.urandom(_COSH_RC_KEY_SIZE)
    create_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | common_flags
    try:
        fd = os.open(key_path, create_flags, 0o600)
    except FileExistsError:
        return _read_existing()
    except OSError:
        return None
    try:
        os.write(fd, secret)
    except OSError:
        try:
            os.unlink(key_path)
        except OSError:
            pass
        return None
    finally:
        os.close(fd)
    return secret


def _cosh_rc_mac(key: bytes, restore_command: str, stripped_command: str) -> str:
    msg = (
        _COSH_RC_MAC_DOMAIN
        + restore_command.encode("utf-8")
        + b"\x00"
        + stripped_command.encode("utf-8")
    )
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def encode_restore_token(restore_command: str, stripped_command: str) -> str | None:
    """Create an HMAC-authenticated COSH_RC token bound to *stripped_command*.

    Only commands whose ``strip_sudo(restore_command)`` matches
    *stripped_command* are eligible, preventing command substitution.
    """
    stripped, had_sudo = strip_sudo(restore_command)
    if not had_sudo or stripped != stripped_command:
        return None
    key = _load_or_create_cosh_rc_key(create=True)
    if key is None:
        return None
    b64 = base64.b64encode(restore_command.encode("utf-8")).decode("ascii")
    mac = _cosh_rc_mac(key, restore_command, stripped_command)
    return f"{b64}.{mac}"


def verify_restore_token(token: str, stripped_command: str) -> str | None:
    """Verify a COSH_RC token against both the per-user HMAC key and strip_sudo."""
    if "." not in token:
        return None
    b64_part, mac_part = token.split(".", 1)
    if not b64_part or len(mac_part) != 64:
        return None
    try:
        decoded = base64.b64decode(b64_part, validate=True).decode("utf-8")
    except Exception:
        return None
    stripped, had_sudo = strip_sudo(decoded)
    if not had_sudo or stripped != stripped_command:
        return None
    key = _load_or_create_cosh_rc_key(create=False)
    if key is None:
        return None
    expected = _cosh_rc_mac(key, decoded, stripped_command)
    if not hmac.compare_digest(mac_part, expected):
        return None
    return decoded
