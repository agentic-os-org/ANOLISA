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

"""Setup script: configure a fresh environment for claw-eval + ce-runner.

Prerequisites:
  - Docker installed and running
  - openclaw installed and gateway configured

Usage:
    python scripts/setup_env.py              # Full setup
    python scripts/setup_env.py --check      # Check-only (no modifications)
    python scripts/setup_env.py --verbose    # Detailed debug output
    python scripts/setup_env.py --fixtures   # Only download/extract task fixtures
    python scripts/setup_env.py --skip-fixtures  # Full setup, skip fixture step
    python scripts/setup_env.py --help       # Show this help and exit

Environment variables:
  Required (for full setup; otherwise model config step is skipped with a warning):
    MODEL_API_KEY        API key shared by agent model, judge, and user-agent model.

  Optional:
    MODEL_BASE_URL       Override base URL shared by all roles
                         (default: https://dashscope.aliyuncs.com/compatible-mode/v1).
    MODEL_ID             Override agent model id (default: qwen3.6-plus).
    JUDGE_MODEL_ID       Override judge model id (default: qwen3.6-plus).
                         Use this together with MODEL_ID to evaluate one model
                         while grading with a different one (base_url stays shared).
    HF_TOKEN /           Hugging Face token for gated/authenticated fixture
    HUGGING_FACE_HUB_TOKEN  download from the claw-eval/Claw-Eval dataset.

  --check mode additionally inspects MODEL_*/JUDGE_* env vars as fallbacks when
  the corresponding fields are missing in claw-eval/config.yaml.
"""

import sys

if sys.version_info < (3, 11):
    print(
        f"[setup] ERROR: Python >= 3.11 required, found {sys.version.split()[0]}\n"
        f"  Current interpreter: {sys.executable}"
    )
    sys.exit(1)

import argparse
import inspect
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit, urlunsplit


def _configure_stdio_safe() -> None:
    """Keep Unicode status lines printable under legacy console encodings.

    When the active stream encoding cannot represent arbitrary Unicode (for
    example ascii, cp936 or cp1252), switch the stream to UTF-8. Otherwise
    keep the caller-selected encoding and only relax encode errors.
    """
    probe = "邮件€😀"
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        encoding = getattr(stream, "encoding", None)
        try:
            if encoding:
                try:
                    probe.encode(encoding)
                except (UnicodeEncodeError, LookupError):
                    reconfigure(encoding="utf-8", errors="replace")
                else:
                    reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_home(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return bool(value.strip()) and not _has_control_chars(value) and path.is_absolute()


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _is_bare_home_target(raw: str) -> bool:
    return raw == "~" or (os.name != "nt" and raw.startswith("~") and "/" not in raw and not raw.startswith("~\\"))


def _control_char_error(raw: str, *, label: str) -> ValueError:
    detail = "NUL or control characters" if "\x00" in raw else "control characters"
    return ValueError(f"{label} must not contain {detail}")


def _has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by leading ``~`` is usable."""
    is_current = _is_current_user_tilde(raw)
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
    if not is_current:
        if raw.startswith("~\\"):
            return False
        try:
            import pwd

            getpwnam = getattr(pwd, "getpwnam", None)
            return callable(getpwnam) and _valid_home(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    if "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        return _valid_home(str(Path.home()))
    except RuntimeError:
        return False


def _expand_path(path: str | Path, *, label: str = "--config") -> Path:
    raw = os.fsdecode(os.fspath(path))
    if _has_control_chars(raw):
        raise _control_char_error(raw, label=label)
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    seps = _platform_separators()
    if (
        raw.endswith(seps)
        or raw in (".", "..")
        or any(raw.endswith((f"{s}.", f"{s}..")) for s in seps)
    ):
        raise ValueError(f"{label} must be a file, not a directory: {raw}")
    if raw.startswith("~"):
        is_current = _is_current_user_tilde(raw)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not _has_available_home(raw):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if _is_bare_home_target(raw):
                raise ValueError(f"{label} must be a file, not a directory: {raw}")
            try:
                expanded = os.path.expanduser(raw)
            except RuntimeError as exc:
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank") from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and is_current and _valid_home(home_env):
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
                else:
                    raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if not _valid_home(expanded):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if expanded.endswith(seps):
                raise ValueError(f"{label} must be a file, not a directory: {raw}")
            return Path(expanded)
    resolved = Path(raw)
    if not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _validate_config_file_target(path: Path, *, label: str = "--config") -> Path:
    """Reject directory targets, broken symlinks, non-regular files, bad ancestors, and ELOOP."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        for ancestor in path.parents:
            try:
                anc_st = os.lstat(ancestor)
            except FileNotFoundError:
                continue
            except NotADirectoryError as exc:
                raise ValueError(f"{label} has a non-directory ancestor: {ancestor}") from exc
            except OSError as exc:
                raise ValueError(f"Invalid {label} {path}: {exc}") from exc
            if stat.S_ISLNK(anc_st.st_mode):
                try:
                    anc_st = os.stat(ancestor)
                except FileNotFoundError:
                    raise ValueError(f"{label} has a non-directory ancestor: {ancestor}") from None
                except OSError as exc:
                    raise ValueError(f"Invalid {label} {path}: {exc}") from exc
            if not stat.S_ISDIR(anc_st.st_mode):
                raise ValueError(f"{label} has a non-directory ancestor: {ancestor}")
            break
        return path
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
    except OSError as exc:
        raise ValueError(f"Invalid {label} {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        try:
            st = os.stat(path)
        except FileNotFoundError:
            raise ValueError(f"{label} is a broken symlink: {path}") from None
        except OSError as exc:
            raise ValueError(f"Invalid {label} {path}: {exc}") from exc
    if stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{label} is a directory, not a file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    return path


def _resolve_home_dir() -> Path | None:
    """Resolve the current user's home directory using the same guarded HOME fallback."""
    if not _has_available_home("~"):
        return None
    try:
        expanded = os.path.expanduser("~")
    except RuntimeError:
        expanded = "~"
    if expanded.startswith("~"):
        home_env = os.environ.get("HOME", "")
        if os.name == "nt" and _valid_home(home_env):
            expanded = home_env
        else:
            return None
    return Path(expanded) if _valid_home(expanded) else None


def _default_openclaw_config() -> Path | None:
    home_dir = _resolve_home_dir()
    return (home_dir / ".openclaw" / "openclaw.json") if home_dir is not None else None


REPO_ROOT = Path(__file__).resolve().parent.parent
CLAW_EVAL_DIR = REPO_ROOT / "claw-eval"
_DEFAULT_OPENCLAW_CONFIG = _default_openclaw_config()


def _initial_openclaw_config() -> Path | None:
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    try:
        return _expand_path(raw_env, label="OPENCLAW_CONFIG") if raw_env and raw_env.strip() else _DEFAULT_OPENCLAW_CONFIG
    except ValueError:
        return None


_INITIAL_OPENCLAW_CONFIG = _initial_openclaw_config()
OPENCLAW_CONFIG = _INITIAL_OPENCLAW_CONFIG
VENV_DIR = REPO_ROOT / ".venv"


def _validate_explicit_config_path(config_path: str | Path) -> str:
    """Validate an explicit --config / config_path value without stripping valid paths."""
    raw = os.fspath(config_path)
    if not isinstance(raw, str):
        raw = os.fsdecode(raw)
    if _has_control_chars(raw):
        raise _control_char_error(raw, label="--config")
    if not raw.strip():
        raise ValueError("--config must not be empty")
    return raw


def _nonblank_config_arg(value: str) -> str:
    try:
        return _validate_explicit_config_path(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def resolve_openclaw_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve openclaw.json path: explicit arg > patched global > env > default."""
    if config_path is not None:
        return _expand_path(_validate_explicit_config_path(config_path), label="--config")
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        if OPENCLAW_CONFIG is None:
            raise ValueError("OPENCLAW_CONFIG must not be empty")
        return _expand_path(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG")
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    if raw_env is not None:
        if _has_control_chars(raw_env):
            raise _control_char_error(raw_env, label="OPENCLAW_CONFIG")
        if raw_env.strip():
            return _expand_path(raw_env, label="OPENCLAW_CONFIG")
    if not _has_available_home("~"):
        raise ValueError("Cannot resolve default openclaw config path: home directory is unavailable or blank")
    return _expand_path("~/.openclaw/openclaw.json", label="OPENCLAW_CONFIG")


def validate_openclaw_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve and validate the OpenClaw config file target before filesystem or gateway use."""
    label = "--config" if config_path is not None else "OPENCLAW_CONFIG"
    return _validate_config_file_target(resolve_openclaw_config_path(config_path), label=label)


def _gateway_env(config_path: str | Path | None = None) -> dict[str, str]:
    """Return a child environment pinned to the resolved OpenClaw config."""
    abs_config = os.path.abspath(validate_openclaw_config_path(config_path))
    env = os.environ.copy()
    env["OPENCLAW_CONFIG"] = abs_config
    env["OPENCLAW_CONFIG_PATH"] = abs_config
    env["OPENCLAW_STATE_DIR"] = os.path.dirname(abs_config)
    env.pop("OPENCLAW_HOME", None)
    env.pop("OPENCLAW_PROFILE", None)
    return env


def _call_check_openclaw_plugins(check_fn, env: dict[str, str]) -> list[str]:
    """Invoke *check_fn* with *env* when accepted, preserving zero-arg stubs."""
    try:
        params = inspect.signature(check_fn).parameters
    except (TypeError, ValueError):
        return check_fn()
    env_param = params.get("env")
    accepts_env = (
        env_param is not None
        and env_param.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ) or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_env:
        return check_fn(env=env)
    return check_fn()

# claw-eval upstream repo and pinned revision. In the anolisa monorepo claw-eval
# is not tracked as a git submodule, so the pin lives here explicitly to keep
# setups reproducible (previously recorded via the submodule gitlink).
CLAW_EVAL_REPO = "https://github.com/LPhgh/claw-eval.git"
CLAW_EVAL_REV = "4e3de7b4e4c85e030b71ec81a007cf46353dd2e3"

# Task fixtures (videos, etc.) are not shipped in the claw-eval git repo due to
# file-size limits; they live in the Hugging Face dataset and must be fetched
# and unpacked into claw-eval/ (the archive roots at tasks/<id>/fixtures/...).
HF_DATASET = "claw-eval/Claw-Eval"
FIXTURES_URL = (
    f"https://huggingface.co/datasets/{HF_DATASET}"
    "/resolve/main/data/fixtures.tar.gz"
)
FIXTURES_ARCHIVE = REPO_ROOT / ".cache" / "fixtures.tar.gz"
CLAW_EVAL_TASKS_DIR = CLAW_EVAL_DIR / "tasks"

# Global verbosity flag (set via --verbose CLI arg)
VERBOSE = "--verbose" in sys.argv or "-v" in sys.argv


def parse_cli_args(argv: list[str]) -> argparse.Namespace:
    """Parse the setup flags, rejecting unknown arguments.

    Without this, a typo such as `--chek` silently fell through to the full
    install path: the script rewrote the host's OpenClaw config, installed
    global npm packages and built Docker images while the caller believed it had
    asked for a read-only check. argparse exits 2 on an unknown flag before any
    step runs.
    """
    parser = argparse.ArgumentParser(
        prog="setup_env.py",
        description="Prepare the claw-eval + ce-runner environment.",
        add_help=False,
    )
    parser.add_argument(
        "--check", action="store_true", help="check only; make no changes"
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="verbose output"
    )
    parser.add_argument(
        "--fixtures", action="store_true", help="only download/extract fixtures"
    )
    parser.add_argument(
        "--skip-fixtures",
        action="store_true",
        help="skip the fixture step during full setup",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        type=_nonblank_config_arg,
        help="path to openclaw.json (default: $OPENCLAW_CONFIG or ~/.openclaw/openclaw.json)",
    )
    parser.add_argument(
        "--help", "-h", action="store_true", help="show the script help and exit"
    )
    return parser.parse_args(argv)


def _venv_python() -> Path:
    """Return the python executable inside the project venv (POSIX/Windows aware)."""
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _pip_install_cmd() -> list[str]:
    """Return the uv pip install command targeting the project venv."""
    return ["uv", "pip", "install", "--python", str(_venv_python())]


_CREDENTIAL_PARAM = re.compile(
    r"(?:^|[^a-z0-9])(?:keys?|apikey|(?:aws)?accesskey(?:id)?|tokens?|"
    r"(?:access|refresh|id|api|auth|bearer)token|secrets?|(?:api|client)secret|"
    r"passwords?|passwd|pwd|auth|oauth|authorization|sig|signatures?|"
    r"credentials?)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")


def _redact_url_params(text: str) -> str:
    fields = re.split(r"([&;])", text)
    for index in range(0, len(fields), 2):
        name, sep, value = fields[index].partition("=")
        if sep and value and _CREDENTIAL_PARAM.search(unquote_plus(name)):
            fields[index] = name + "=***"
    return "".join(fields)


def _redact_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    query = _redact_url_params(parts.query)
    fragment = _redact_url_params(parts.fragment)
    if (netloc, query, fragment) == (parts.netloc, parts.query, parts.fragment):
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def _redact_text(text: str) -> str:
    return _URL_IN_TEXT.sub(lambda match: _redact_url(match.group(0)), text)


def log(msg: str):
    print(f"[setup] {msg}")


def log_verbose(msg: str):
    """Only print when --verbose is active."""
    if VERBOSE:
        print(f"[setup][DEBUG] {msg}")


def run(
    cmd: list[str],
    check: bool = True,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    cmd_str = _redact_text(" ".join(cmd))
    log_verbose(f"$ {cmd_str}")
    t0 = time.time()
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        elapsed = time.time() - t0
        log(f"TIMEOUT after {elapsed:.1f}s (limit {timeout}s): {cmd_str}")
        log(f"  Hint: check network connectivity or increase timeout")
        sys.exit(1)
    except FileNotFoundError as e:
        # Re-raise so callers with try/except FileNotFoundError still work
        raise
    elapsed = time.time() - t0
    log_verbose(f"  completed in {elapsed:.1f}s (rc={result.returncode})")
    if VERBOSE and result.stdout.strip():
        # Show first few lines of stdout in verbose mode
        stdout_preview = result.stdout.strip().splitlines()[:5]
        for line in stdout_preview:
            log_verbose(f"  [stdout] {_redact_text(line)}")
        if len(result.stdout.strip().splitlines()) > 5:
            log_verbose(f"  [stdout] ... ({len(result.stdout.strip().splitlines())} lines total)")
    if check and result.returncode != 0:
        log(f"")
        log(f"{'─' * 60}")
        log(f"COMMAND FAILED (rc={result.returncode}, {elapsed:.1f}s)")
        log(f"{'─' * 60}")
        log(f"  cmd: {cmd_str}")
        log(f"  cwd: {os.getcwd()}")
        log(f"  PATH: {os.environ.get('PATH', '(unset)')[:200]}")
        log(f"  VIRTUAL_ENV: {os.environ.get('VIRTUAL_ENV', '(unset)')}")
        if result.stderr.strip():
            log(f"  ┌── stderr ──")
            for line in result.stderr.strip().splitlines()[:30]:
                log(f"  │ {_redact_text(line)}")
            if len(result.stderr.strip().splitlines()) > 30:
                log(f"  │ ... ({len(result.stderr.strip().splitlines())} lines total)")
            log(f"  └────────────")
        if result.stdout.strip():
            log(f"  ┌── stdout ──")
            for line in result.stdout.strip().splitlines()[:15]:
                log(f"  │ {_redact_text(line)}")
            if len(result.stdout.strip().splitlines()) > 15:
                log(f"  │ ... ({len(result.stdout.strip().splitlines())} lines total)")
            log(f"  └────────────")
        if not result.stderr.strip() and not result.stdout.strip():
            log(f"  (no stdout/stderr output)")
        log(f"{'─' * 60}")
        sys.exit(1)
    return result


REQUIRED_OPENCLAW_VERSION = "2026.4.22"
_REQUIRED_VERSION_TUPLE = (2026, 4, 22)


def _parse_version_tuple(version_str: str) -> tuple[int, ...] | None:
    """Parse version string like '2026.4.22' into a comparable tuple."""
    try:
        return tuple(int(x) for x in version_str.split("."))
    except (ValueError, AttributeError):
        return None


def create_venv():
    """Create a virtual environment at REPO_ROOT/.venv via uv.

    After creation, set VIRTUAL_ENV / PATH so subsequent subprocesses
    (e.g. ce-runner / claw-eval CLIs) resolve binaries from the venv.
    """
    venv_py = _venv_python()
    if venv_py.exists():
        log(f"  ✅ venv exists at {VENV_DIR}")
    else:
        log(f"Creating virtual environment at {VENV_DIR}...")
        run(["uv", "venv", str(VENV_DIR)])
        if not venv_py.exists():
            log(f"  ❌ venv creation failed: {venv_py} not found")
            sys.exit(1)
        log(f"  ✅ venv created at {VENV_DIR}")

    # Make the venv "active" for downstream subprocess calls
    os.environ["VIRTUAL_ENV"] = str(VENV_DIR)
    bin_dir = VENV_DIR / ("Scripts" if os.name == "nt" else "bin")
    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


_UV_CHECK_TIMEOUT = 15


def ensure_uv(*, check_timeout: float = _UV_CHECK_TIMEOUT):
    """Ensure uv is available. Install via official standalone installer if missing.

    Fatal — exits if uv cannot be obtained. uv is the sole package manager
    used by this setup; there is no pip fallback.
    """
    try:
        result = subprocess.run(
            ["uv", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=check_timeout,
        )
        if result.returncode == 0:
            log(f"  ✅ uv detected: {result.stdout.strip()}")
            return
    except FileNotFoundError:
        pass
    except subprocess.TimeoutExpired:
        log(f"  [WARN] existing 'uv --version' timed out after {check_timeout}s; reinstalling uv...")

    log("  uv not found, installing via official installer...")
    install = run(
        ["sh", "-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"],
        check=False, timeout=120,
    )
    if install.returncode != 0:
        log("ERROR: uv installer failed")
        log("  Try manually: curl -LsSf https://astral.sh/uv/install.sh | sh")
        sys.exit(1)

    # The installer places the binary in ~/.local/bin (or ~/.cargo/bin on some systems)
    home_dir = _resolve_home_dir()
    for candidate in ([home_dir / ".local" / "bin", home_dir / ".cargo" / "bin"] if home_dir else []):
        if (candidate / "uv").exists():
            os.environ["PATH"] = str(candidate) + os.pathsep + os.environ.get("PATH", "")
            break

    if not shutil.which("uv"):
        log("ERROR: uv installed but not found on PATH")
        log("  Add ~/.local/bin to your PATH and re-run")
        sys.exit(1)

    try:
        result = subprocess.run(
            ["uv", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=check_timeout,
        )
    except subprocess.TimeoutExpired:
        log(f"ERROR: installed 'uv --version' timed out after {check_timeout}s")
        sys.exit(1)
    log(f"  ✅ uv installed: {result.stdout.strip()}")


def check_prerequisites() -> tuple[list[str], list[str]]:
    """Check that required tools are installed and meet version requirements.

    Returns:
        (errors, warnings) — errors are fatal, warnings are informational.
    """
    errors: list[str] = []
    warnings: list[str] = []

    # Python version (redundant with top-level guard, but reports cleanly)
    py_ver = sys.version_info
    if py_ver < (3, 11):
        errors.append(f"Python >= 3.11 required, found {py_ver.major}.{py_ver.minor}.{py_ver.micro}")

    # git: required for submodule init
    try:
        result = run(["git", "--version"], check=False)
        if result.returncode != 0:
            errors.append("git installed but not working")
        else:
            log_verbose(f"  git: {result.stdout.strip()}")
    except FileNotFoundError:
        errors.append("git not installed (required for submodule init)")

    # curl: required for uv standalone installer
    try:
        result = run(["curl", "--version"], check=False)
        if result.returncode != 0:
            errors.append("curl installed but not working")
        else:
            log_verbose(f"  curl: {result.stdout.strip().splitlines()[0]}")
    except FileNotFoundError:
        errors.append("curl not installed (required for uv installer)")

    # Docker: must be installed and daemon running
    try:
        result = run(["docker", "info"], check=False)
        if result.returncode != 0:
            errors.append("Docker daemon is not running (run `docker info` to verify)")
    except FileNotFoundError:
        errors.append("docker not installed")

    # Node.js / npm: required for mcporter and openclaw
    try:
        result = run(["node", "--version"], check=False)
        if result.returncode != 0:
            errors.append("node installed but not working")
        else:
            node_ver = result.stdout.strip()
            log_verbose(f"  node: {node_ver}")
            # Extract major version from vXX.Y.Z
            match = re.match(r"v?(\d+)", node_ver)
            if not match:
                errors.append(f"node: cannot parse version {node_ver!r}")
            elif int(match.group(1)) < 18:
                errors.append(f"Node.js >= 18 required, found {node_ver}")
    except FileNotFoundError:
        errors.append("node (Node.js) not installed (required for openclaw and mcporter)")

    try:
        result = run(["npm", "--version"], check=False)
        if result.returncode != 0:
            errors.append("npm installed but not working (required for mcporter)")
        else:
            log_verbose(f"  npm: {result.stdout.strip()}")
    except FileNotFoundError:
        errors.append("npm not found (required for mcporter installation)")

    # openclaw: version must be >= 2026.4.22
    try:
        result = run(["openclaw", "--version"], check=False)
        if result.returncode != 0:
            errors.append("openclaw installed but not working")
        else:
            version = result.stdout.strip().split("\n")[0].strip()
            # Extract version number from strings like "OpenClaw 2026.4.22 (00bd2cf)"
            match = re.search(r"(\d+\.\d+\.\d+)", version)
            if not match:
                errors.append(f"openclaw: cannot parse version {version!r}")
            else:
                version_clean = match.group(1)
                version_tuple = _parse_version_tuple(version_clean)
                if version_tuple is None:
                    errors.append(f"openclaw: cannot parse version {version!r}")
                elif version_tuple < _REQUIRED_VERSION_TUPLE:
                    errors.append(
                        f"openclaw version too old: found {version!r}, "
                        f"require >= {REQUIRED_OPENCLAW_VERSION}"
                    )
                elif version_tuple > _REQUIRED_VERSION_TUPLE:
                    warnings.append(
                        f"openclaw {version_clean}: newer than tested {REQUIRED_OPENCLAW_VERSION}, "
                        f"compatibility not guaranteed"
                    )
    except FileNotFoundError:
        errors.append("openclaw not installed")

    return errors, warnings


def init_submodules():
    """Ensure claw-eval sources are present at the pinned revision.

    The monorepo does not register claw-eval as a git submodule, so clone the
    upstream repo and check out the pinned commit instead of running
    `git submodule update`. Idempotent: skips when already populated.
    """
    if (CLAW_EVAL_DIR / "pyproject.toml").exists():
        return
    log(f"Cloning claw-eval into {CLAW_EVAL_DIR}...")
    run(["git", "clone", CLAW_EVAL_REPO, str(CLAW_EVAL_DIR)])
    log(f"Checking out pinned claw-eval revision {CLAW_EVAL_REV[:10]}...")
    run(["git", "-C", str(CLAW_EVAL_DIR), "checkout", CLAW_EVAL_REV])


def setup_python_deps():
    """Install all Python dependencies for ce-runner and claw-eval (full)."""
    pip_cmd = _pip_install_cmd()

    log("Installing ce-runner (with dev dependencies)...")
    run(pip_cmd + ["-e", str(REPO_ROOT) + "[dev]", "-q"])

    # Install claw-eval with all extras
    claw_eval_pyproject = CLAW_EVAL_DIR / "pyproject.toml"
    if claw_eval_pyproject.exists():
        log("Installing claw-eval (mock, sandbox)...")
        run(pip_cmd + ["-e", str(CLAW_EVAL_DIR) + "[mock,sandbox]", "-q"])

    # Belt-and-braces: also apply claw-eval/requirements.txt so any drift
    # between pyproject.toml and the requirements file is caught here.
    # Note: if requirements.txt itself is missing entries (e.g. trafilatura,
    # requests), fix it in the claw-eval submodule.
    main_reqs = CLAW_EVAL_DIR / "requirements.txt"
    if main_reqs.exists():
        log("Applying claw-eval/requirements.txt (fallback)...")
        run(pip_cmd + ["-r", str(main_reqs), "-q"])

    # Sandbox server dependencies (Pillow, pdf2image, opencv, etc.)
    sandbox_reqs = CLAW_EVAL_DIR / "requirements-sandbox-server.txt"
    if sandbox_reqs.exists():
        log("Installing sandbox server dependencies...")
        run(pip_cmd + ["-r", str(sandbox_reqs), "-q"])

    # Standalone venv inside claw-eval/ so `uv run` / `claw-eval` invoked
    # from that directory work out of the box without contaminating the
    # ce-runner venv with `uv sync`.
    if claw_eval_pyproject.exists():
        _setup_claw_eval_venv(main_reqs, sandbox_reqs)


def _setup_claw_eval_venv(main_reqs: Path, sandbox_reqs: Path) -> None:
    """Create claw-eval/.venv with claw-eval[mock,sandbox] installed.

    Independent from REPO_ROOT/.venv so running `uv sync` or `uv run` inside
    claw-eval/ never tears down ce-runner's environment.
    """
    venv_dir = CLAW_EVAL_DIR / ".venv"
    venv_py = venv_dir / ("Scripts" if os.name == "nt" else "bin") / (
        "python.exe" if os.name == "nt" else "python"
    )

    if not venv_py.exists():
        log(f"Creating claw-eval venv at {venv_dir}...")
        run(["uv", "venv", str(venv_dir)])
    else:
        log(f"  ✅ claw-eval venv exists at {venv_dir}")

    claw_pip = ["uv", "pip", "install", "--python", str(venv_py)]
    log("Installing claw-eval[mock,sandbox] into claw-eval/.venv...")
    run(claw_pip + ["-e", str(CLAW_EVAL_DIR) + "[mock,sandbox]", "-q"])

    if main_reqs.exists():
        run(claw_pip + ["-r", str(main_reqs), "-q"])
    if sandbox_reqs.exists():
        run(claw_pip + ["-r", str(sandbox_reqs), "-q"])


def _gateway_status_is_running(text: str) -> bool:
    """Return True only when gateway status reports a running runtime."""
    combined = text.lower()
    return ("runtime: running" in combined) or ("runtime running" in combined)


def _gateway_is_running(config_path: str | Path | None = None) -> bool:
    """Check if openclaw gateway is currently running."""
    try:
        status = run(["openclaw", "gateway", "status"], check=False, env=_gateway_env(config_path))
    except FileNotFoundError:
        return False
    return _gateway_status_is_running(status.stdout + "\n" + status.stderr)


def _start_gateway(config_path: str | Path | None = None) -> bool:
    """Attempt to install (if needed) and start the gateway. Returns True if running."""
    resolved_config = resolve_openclaw_config_path(config_path)
    env = _gateway_env(resolved_config)
    try:
        status = run(["openclaw", "gateway", "status"], check=False, env=env)
    except FileNotFoundError:
        return False

    combined = (status.stdout + "\n" + status.stderr).lower()

    # Install if service missing/disabled
    install_markers = (
        "not installed", "no service", "service not found",
        "could not find service", "(disabled)", "service disabled",
    )
    if any(m in combined for m in install_markers):
        log("  Gateway service missing/disabled, running 'openclaw gateway install'...")
        install = run(["openclaw", "gateway", "install"], check=False, env=env)
        if install.returncode != 0:
            return False
        log("  ✅ gateway service installed")

    # Already running?
    if _gateway_is_running(resolved_config):
        return True

    # Start
    start = run(["openclaw", "gateway", "start"], check=False, env=env)
    if start.returncode != 0:
        return False

    return _gateway_is_running(resolved_config)


def setup_openclaw_config(config_path: str | Path | None = None):
    """Configure openclaw settings for ce-runner.

    Verifies gateway health BEFORE modifying config (fatal if already broken),
    then applies config changes, then re-verifies gateway (diagnoses config issue
    if it broke).
    """
    resolved_config = resolve_openclaw_config_path(config_path)
    if not resolved_config.exists():
        log(f"ERROR: openclaw config not found at {resolved_config}")
        log("  Run 'openclaw' once to initialize, then re-run this script.")
        sys.exit(1)
    if resolved_config.is_dir():
        log(f"ERROR: openclaw config path is a directory: {resolved_config}")
        sys.exit(1)

    # Pre-config health check: gateway must be startable with current config
    log("Verifying gateway health before config changes...")
    if not _start_gateway(resolved_config):
        log("ERROR: openclaw gateway cannot start with current (unmodified) config")
        log("  Fix your openclaw installation before running setup_env.")
        log("  Try: openclaw gateway status / openclaw gateway install")
        sys.exit(1)
    log("  ✅ gateway healthy (pre-config)")

    # Apply config changes
    log("Configuring openclaw settings...")
    configure_script = REPO_ROOT / "scripts" / "configure_openclaw.py"
    if configure_script.exists():
        run([sys.executable, str(configure_script), "--config", str(resolved_config)])
    else:
        log(f"WARNING: {configure_script} not found, skipping openclaw config")
        return

    # Post-config health check: restart gateway with new config
    log("Restarting gateway to verify new config...")
    run(["openclaw", "gateway", "restart"], check=False, env=_gateway_env(resolved_config))

    if _gateway_is_running(resolved_config):
        log("  ✅ gateway healthy (post-config)")
    else:
        log("ERROR: gateway failed to start after config changes")
        log(f"  Config file: {resolved_config}")
        log("  The config modification likely introduced an error.")
        log("  Inspect with: openclaw gateway status")
        sys.exit(1)


def ensure_openclaw_gateway(config_path: str | Path | None = None):
    """Final gateway check — ensure it's running before proceeding."""
    log("Checking openclaw gateway status...")
    if _gateway_is_running(config_path):
        log("  ✅ openclaw gateway running")
        return

    if _start_gateway(config_path):
        log("  ✅ openclaw gateway started")
    else:
        log("ERROR: openclaw gateway cannot start")
        log("  Try: openclaw gateway status")
        sys.exit(1)


def setup_model_config():
    """Configure model settings for claw-eval (non-interactive, uses env var)."""
    api_key = os.environ.get("MODEL_API_KEY", "").strip()
    if not api_key:
        print()
        log("╔" + "═" * 58 + "╗")
        log("║" + " ⚠️  MODEL_API_KEY not set".ljust(58) + "║")
        log("║" + "".ljust(58) + "║")
        log("║" + " Model configuration skipped.".ljust(58) + "║")
        log("║" + " Run with: MODEL_API_KEY=sk-xxx python scripts/setup_env.py".ljust(58) + "║")
        log("╚" + "═" * 58 + "╝")
        print()
        return

    configure_script = REPO_ROOT / "scripts" / "configure_model.py"
    if not configure_script.exists():
        log("WARNING: configure_model.py not found, skipping")
        return

    # run() prints the command on failure. The script reads the key from MODEL_API_KEY.
    cmd = [str(_venv_python()), str(configure_script), "--non-interactive"]
    if base_url := os.environ.get("MODEL_BASE_URL", "").strip():
        cmd += ["--base-url", base_url]
    if model_id := os.environ.get("MODEL_ID", "").strip():
        cmd += ["--model-id", model_id]
    if judge_model_id := os.environ.get("JUDGE_MODEL_ID", "").strip():
        cmd += ["--judge-model-id", judge_model_id]

    log("Configuring model settings...")
    run(cmd)


def setup_mcporter():
    """Install mcporter CLI for MCP tool access."""
    log("Installing mcporter...")
    if not shutil.which("npm"):
        log("  ⚠️  npm not found, skipping mcporter (warned in prerequisites)")
        return

    result = run(["npm", "install", "-g", "mcporter"], check=False)
    if result.returncode != 0:
        log("ERROR: mcporter installation failed (required for MCP tool dispatch)")
        log("  Try manually: npm install -g mcporter")
        sys.exit(1)

    ver = run(["mcporter", "--version"], check=False)
    if ver.returncode != 0:
        log("ERROR: mcporter installed but not functional")
        sys.exit(1)
    log(f"  ✅ mcporter installed: {ver.stdout.strip()}")


@contextmanager
def _stage_dockerfile(target: Path, content: bytes) -> Iterator[Path]:
    """Prepare complete bytes on the destination filesystem before publishing."""
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=f".{target.name}.") as directory:
        staged = Path(directory) / target.name
        with staged.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        yield staged


def patch_dockerfile_remove_tuna_mirror():
    """Remove Tsinghua (TUNA) PyPI mirror lines from claw-eval/Dockerfile.agent.

    Backs up the original to Dockerfile.agent.bak (only if backup is absent),
    then strips any '-i https://pypi.tuna.tsinghua.edu.cn/simple' and matching
    '--trusted-host pypi.tuna.tsinghua.edu.cn' lines so pip falls back to the
    official PyPI index inside the sandbox image build.
    """
    dockerfile = CLAW_EVAL_DIR / "Dockerfile.agent"
    if not dockerfile.exists():
        log("  Dockerfile.agent not found, skipping TUNA mirror patch")
        return

    target = dockerfile.resolve(strict=True)
    backup = dockerfile.with_suffix(dockerfile.suffix + ".bak")
    if not target.is_file():
        raise OSError(f"Expected a regular Dockerfile: {target}")
    contents = target.read_bytes()
    if not backup.exists():
        with _stage_dockerfile(backup, contents) as staged:
            shutil.copystat(target, staged)
            # Never replace a backup published by a concurrent installer.
            if os.name == "nt":
                os.rename(staged, backup)  # Windows refuses an existing destination.
            else:
                os.link(staged, backup)
        log(f"  Backed up original Dockerfile.agent to {backup.name}")
    else:
        if not backup.is_file() or backup.resolve(strict=True) == target:
            raise OSError(f"Expected a separate Dockerfile backup: {backup}")
        log(f"  Backup already exists at {backup.name}, leaving untouched")

    # Decode bytes directly so editing a mirror line preserves other line endings.
    original = contents.decode("utf-8")
    new_lines: list[str] = []
    removed = 0
    dropped_terminal_line = False
    for line in original.splitlines(keepends=True):
        stripped = line.strip().rstrip("\\").strip()
        if stripped.startswith("-i https://pypi.tuna.tsinghua.edu.cn") or stripped.startswith(
            "--trusted-host pypi.tuna.tsinghua.edu.cn"
        ):
            removed += 1
            dropped_terminal_line = not line.rstrip("\r\n").rstrip().endswith("\\")
            continue
        if dropped_terminal_line and new_lines:
            new_lines[-1] = re.sub(r"[ \t]*\\(\r?\n|\r)?$", r"\1", new_lines[-1])
            dropped_terminal_line = False
        new_lines.append(line)
    if dropped_terminal_line and new_lines:
        new_lines[-1] = re.sub(r"[ \t]*\\(\r?\n|\r)?$", r"\1", new_lines[-1])
    new_content = "".join(new_lines).replace(" (PyPI via TUNA mirror)", "")

    if new_content == original:
        log("  No TUNA mirror lines found; Dockerfile.agent unchanged")
        return

    with _stage_dockerfile(target, new_content.encode("utf-8")) as staged:
        # A rename alone can replace a read-only file in a writable directory.
        # Recheck write access and the bytes we based the patch on without truncating.
        with target.open("r+b") as current:
            if current.read() != contents:
                raise OSError(f"Dockerfile changed during setup: {target}")
        shutil.copymode(target, staged)
        os.replace(staged, target)
    log(f"  ✅ Removed {removed} TUNA mirror line(s) from Dockerfile.agent")


def setup_sandbox_image():
    """Build Docker sandbox image if Dockerfile exists."""
    dockerfile = CLAW_EVAL_DIR / "Dockerfile.agent"
    if not dockerfile.exists():
        log("WARNING: Dockerfile.agent not found, skipping sandbox image build")
        return

    log("Building sandbox Docker image...")
    run(["docker", "build", "-f", str(dockerfile), "-t", "claw-eval-agent:latest",
         str(CLAW_EVAL_DIR)], timeout=900)
    log("  Image built: claw-eval-agent:latest")


def _scan_missing_fixtures() -> dict[str, list[str]] | None:
    """Return {task_yaml: [missing_rel_paths]} across all claw-eval tasks.

    Runs the scan in a ``uv run`` subprocess so that ce_runner's third-party
    dependencies (yaml, httpx, …) are resolved from the project venv — even
    when setup_env.py itself was invoked with a bare system Python that lacks
    those packages.

    Returns ``None`` when the scan cannot be performed (e.g. uv not available,
    venv not ready yet), signalling the caller to fall back to a conservative
    "assume missing" strategy.
    """
    if not CLAW_EVAL_TASKS_DIR.exists():
        return {}

    scan_script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, {src!r})\n"
        "from ce_runner.preflight import find_missing_fixtures_in_tasks_dir\n"
        "print(json.dumps(find_missing_fixtures_in_tasks_dir(Path({tasks!r}))))\n"
    ).format(src=str(REPO_ROOT / "src"), tasks=str(CLAW_EVAL_TASKS_DIR))

    venv_py = _venv_python()
    if not venv_py.exists():
        log_verbose("venv python not found; cannot scan fixtures")
        return None

    try:
        result = subprocess.run(
            [str(venv_py), "-c", scan_script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
            cwd=str(REPO_ROOT),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        log_verbose("uv subprocess unavailable; cannot scan fixtures")
        return None

    if result.returncode != 0:
        log_verbose(f"fixture scan subprocess failed (rc={result.returncode}): "
                    f"{result.stderr.strip()[:200]}")
        return None

    import json as _json
    try:
        return _json.loads(result.stdout)
    except (ValueError, TypeError, RecursionError):
        log_verbose(f"fixture scan produced invalid JSON: {result.stdout[:200]}")
        return None


def _download_fixtures_archive() -> bool:
    """Stream-download the fixtures archive from Hugging Face with resume.

    Writes to a ``.part`` temp file and atomically renames on success. Skips
    the download when the final archive already exists and is non-empty.
    Honours an ``HF_TOKEN`` env var for authenticated/gated access.

    The actual download runs in a venv subprocess (requires httpx), so
    setup_env.py itself does not depend on third-party packages at import time.
    """
    if FIXTURES_ARCHIVE.exists() and FIXTURES_ARCHIVE.stat().st_size > 0:
        log(f"  ✅ archive already present: {FIXTURES_ARCHIVE} "
            f"({FIXTURES_ARCHIVE.stat().st_size / 1e9:.2f} GB)")
        return True

    FIXTURES_ARCHIVE.parent.mkdir(parents=True, exist_ok=True)

    venv_py = _venv_python()
    if not venv_py.exists():
        log("  ❌ venv python not found; cannot download fixtures")
        return False

    download_script = _FIXTURE_DOWNLOAD_SCRIPT.format(
        url=FIXTURES_URL,
        archive=str(FIXTURES_ARCHIVE),
        hf_dataset=HF_DATASET,
    )

    env = os.environ.copy()
    try:
        result = subprocess.run(
            [str(venv_py), "-c", download_script],
            text=True, encoding="utf-8", errors="replace",
            timeout=7200, cwd=str(REPO_ROOT), env=env,
        )
    except subprocess.TimeoutExpired:
        log("  ?? fixture download timed out after 7200s; partial file kept for resume")
        return False
    except OSError as exc:
        log(f"  ?? fixture download failed to start: {exc}")
        return False
    return result.returncode == 0


_FIXTURE_DOWNLOAD_SCRIPT = '''\
import os, sys
import httpx
from pathlib import Path

url = {url!r}
archive = Path({archive!r})
hf_dataset = {hf_dataset!r}
MAX_RANGE_REQUESTS = 4096

part = archive.with_suffix(archive.suffix + ".part")
resume_from = part.stat().st_size if part.exists() else 0

base_headers = {{"Accept-Encoding": "identity"}}
token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
if token:
    base_headers["Authorization"] = f"Bearer {{token}}"
if resume_from:
    print(f"  Resuming download from {{resume_from / 1e6:.1f}} MB...", flush=True)
else:
    print(f"  Downloading fixtures archive (~2.7 GB) from {{hf_dataset}}...", flush=True)


def cleanup_empty_part():
    if part.exists() and part.stat().st_size == 0:
        part.unlink(missing_ok=True)


def fail(message, keep_hint=False):
    cleanup_empty_part()
    print(f"  \\u274c download failed: {{message}}", flush=True)
    if keep_hint and part.exists() and part.stat().st_size > 0:
        print("     Partial file kept for resume; re-run to continue.", flush=True)
    sys.exit(1)


def is_uint(text):
    return bool(text) and text.isascii() and text.isdigit()


def parse_content_length(resp):
    hdrs = resp.headers
    raw_values = (
        hdrs.get_list("content-length")
        if hasattr(hdrs, "get_list")
        else ([hdrs["content-length"]] if "content-length" in hdrs else [])
    )
    if not raw_values:
        return True, None
    parsed = set()
    for raw in raw_values:
        for item in raw.split(","):
            val = item.strip()
            if not is_uint(val):
                return False, None
            parsed.add(int(val))
    return (True, next(iter(parsed))) if len(parsed) == 1 else (False, None)


def parse_content_range(value):
    if not value:
        return None
    unit, sp, rest = value.strip().partition(" ")
    if sp != " " or unit.lower() != "bytes":
        return None
    range_spec, sep, total_str = rest.partition("/")
    start_str, dash, end_str = range_spec.partition("-")
    if not (sep and dash and is_uint(start_str) and is_uint(end_str) and is_uint(total_str)):
        return None
    start, end, total = int(start_str), int(end_str), int(total_str)
    return (start, end, total) if 0 <= start <= end < total else None


def parse_range_total(value):
    if not value:
        return None
    unit, sp, rest = value.strip().partition(" ")
    spec, sep, total_str = rest.partition("/")
    if sp != " " or unit.lower() != "bytes" or not sep or spec != "*" or not is_uint(total_str):
        return None
    total = int(total_str)
    return total if total > 0 else None


expected_total = None
restarted_from_zero = False
complete = False
part_synced = False
next_mark = 5

for _ in range(MAX_RANGE_REQUESTS):
    headers = dict(base_headers)
    if resume_from:
        headers["Range"] = f"bytes={{resume_from}}-"
    try:
        with httpx.stream("GET", url, headers=headers,
                          follow_redirects=True, timeout=60.0) as resp:
            status = resp.status_code
            if status == 416:
                total_size = parse_range_total(resp.headers.get("content-range", ""))
                if resume_from and total_size == resume_from and (
                    expected_total is None or total_size == expected_total
                ):
                    expected_total = total_size
                    complete = True
                    break
                if not restarted_from_zero and resume_from and expected_total is None:
                    print("  Partial file does not match the remote archive; "
                          "restarting from byte 0...", flush=True)
                    part.unlink(missing_ok=True)
                    resume_from = 0
                    restarted_from_zero = True
                    next_mark = 5
                    continue
                print(f"  \\u274c download failed: HTTP {{status}}", flush=True)
                print(f"     URL: {{url}}", flush=True)
                cleanup_empty_part()
                sys.exit(1)
            if status not in (200, 206):
                print(f"  \\u274c download failed: HTTP {{status}}", flush=True)
                print(f"     URL: {{url}}", flush=True)
                if status in (401, 403):
                    print("     Hint: the dataset may be gated \\u2014 set HF_TOKEN and "
                          f"accept the terms at "
                          f"https://huggingface.co/datasets/{{hf_dataset}}", flush=True)
                cleanup_empty_part()
                sys.exit(1)

            cl_ok, declared_length = parse_content_length(resp)
            if not cl_ok:
                fail(f"invalid Content-Length ({{resp.headers.get('content-length', '')!r}})")

            if status == 206:
                raw_range = resp.headers.get("content-range", "")
                parsed = parse_content_range(raw_range)
                if parsed is None:
                    fail(f"invalid HTTP 206 Content-Range ({{raw_range!r}})")
                start, end, range_total = parsed
                if start != resume_from:
                    if not restarted_from_zero and resume_from and expected_total is None:
                        print("  Server returned an unexpected byte range; "
                              "restarting from byte 0...", flush=True)
                        part.unlink(missing_ok=True)
                        resume_from = 0
                        restarted_from_zero = True
                        next_mark = 5
                        continue
                    fail(f"unexpected HTTP 206 range ({{raw_range!r}}; expected start {{resume_from}})")
                if expected_total is not None and range_total != expected_total:
                    fail(f"remote archive size changed mid-download ({{expected_total}} -> {{range_total}})",
                         keep_hint=True)
                range_len = end - start + 1
                if declared_length is not None and declared_length != range_len:
                    fail(f"HTTP 206 Content-Length ({{declared_length}}) != Content-Range length ({{range_len}})")
                mode, downloaded, expected_total, expected_chunk_bytes = (
                    ("ab" if resume_from else "wb"), resume_from, range_total, range_len
                )
            else:
                if declared_length == 0:
                    fail("server returned empty HTTP 200 response (Content-Length: 0)")
                mode, downloaded, expected_total, expected_chunk_bytes, next_mark = (
                    "wb", 0, declared_length, declared_length, 5
                )

            bytes_received = 0
            overlong = False
            with open(part, mode) as f:
                for chunk in resp.iter_bytes(chunk_size=1 << 20):
                    if not chunk:
                        continue
                    if expected_chunk_bytes is not None and bytes_received + len(chunk) > expected_chunk_bytes:
                        overlong = True
                        break
                    f.write(chunk)
                    bytes_received += len(chunk)
                    downloaded += len(chunk)
                    if expected_total:
                        pct = min(downloaded * 100 // expected_total, 100)
                        if pct >= next_mark:
                            print(f"    {{pct:3d}}%  ({{downloaded / 1e9:.2f}}/"
                                  f"{{expected_total / 1e9:.2f}} GB)", flush=True)
                            next_mark = pct - (pct % 5) + 5
                f.flush()
                os.fsync(f.fileno())
                part_synced = True

            if overlong:
                fail(f"server sent more bytes than declared (expected {{expected_chunk_bytes}})", keep_hint=True)
            if bytes_received == 0:
                fail("server returned empty response body")
            if expected_chunk_bytes is not None and bytes_received != expected_chunk_bytes:
                fail(f"truncated response body (expected {{expected_chunk_bytes}} bytes, received {{bytes_received}})",
                     keep_hint=True)

            actual_size = part.stat().st_size
            if actual_size != downloaded:
                fail(f"partial file size mismatch on disk (expected {{downloaded}} bytes, got {{actual_size}})",
                     keep_hint=True)
            if status == 206:
                resume_from = actual_size
                if downloaded < expected_total:
                    continue
                if downloaded > expected_total:
                    fail(f"downloaded archive exceeded Content-Range total ({{downloaded}} > {{expected_total}})")
            complete = True
            break
    except httpx.HTTPError as e:
        cleanup_empty_part()
        print(f"  \\u274c download error: {{e}}", flush=True)
        if part.exists() and part.stat().st_size > 0:
            print("     Partial file kept for resume; re-run to continue.", flush=True)
        sys.exit(1)

if not complete:
    fail(f"incomplete fixture archive after {{MAX_RANGE_REQUESTS}} range requests "
         f"(downloaded {{resume_from}} of {{expected_total}} bytes)", keep_hint=True)
if not part.exists():
    fail("partial archive file missing before publish")
actual_size = part.stat().st_size
if actual_size <= 0:
    fail("downloaded archive is empty (0 bytes)")
if expected_total is not None and actual_size != expected_total:
    fail(f"archive size mismatch on disk (expected {{expected_total}} bytes, got {{actual_size}})",
         keep_hint=True)
if not part_synced:
    with open(part, "rb+") as f:
        f.flush()
        os.fsync(f.fileno())

part.replace(archive)
print(f"  \\u2705 downloaded: {{archive}} "
      f"({{archive.stat().st_size / 1e9:.2f}} GB)", flush=True)
'''


def _is_within_directory(directory: Path, target: Path) -> bool:
    """Return True if *target* resolves to a path inside *directory*."""
    try:
        target.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def _extract_fixtures_archive() -> bool:
    """Safely extract the fixtures archive into claw-eval/tasks/.

    Archive members are rooted at ``<task_id>/fixtures/...`` (e.g.
    ``M001_clock/fixtures/config.json``), so extracting into the tasks
    directory yields the ``tasks/<task_id>/fixtures/...`` layout that
    ``task.yaml`` references.

    Guards against path traversal: rejects members with absolute paths, ``..``
    components, or any resolved destination escaping CLAW_EVAL_TASKS_DIR.
    """
    import tarfile

    if not FIXTURES_ARCHIVE.exists():
        log(f"  ❌ archive not found: {FIXTURES_ARCHIVE}")
        return False

    log(f"  Extracting into {CLAW_EVAL_TASKS_DIR}...")
    CLAW_EVAL_TASKS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(FIXTURES_ARCHIVE, "r:gz") as tar:
            safe_members = []
            for member in tar.getmembers():
                name = member.name
                if not name or "\x00" in name:
                    log("  ⚠️  skipping invalid archive member")
                    continue
                member_path = Path(name)
                if (
                    name.startswith(("/", "\\"))
                    or member_path.is_absolute()
                    or member_path.drive
                    or ".." in member_path.parts
                ):
                    log(f"  ⚠️  skipping unsafe archive member: {name}")
                    continue
                if not (member.isfile() or member.isdir()):
                    log(f"  ⚠️  skipping non-regular archive member: {name}")
                    continue
                dest = CLAW_EVAL_TASKS_DIR / name
                if not _is_within_directory(CLAW_EVAL_TASKS_DIR, dest):
                    log(f"  ⚠️  skipping out-of-tree archive member: {name}")
                    continue
                safe_members.append(member)
            if hasattr(tarfile, "data_filter"):
                tar.extractall(path=CLAW_EVAL_TASKS_DIR, members=safe_members, filter="data")
            else:
                tar.extractall(path=CLAW_EVAL_TASKS_DIR, members=safe_members)
    except (tarfile.TarError, OSError) as e:
        log(f"  ❌ extraction failed: {e}")
        return False

    log("  ✅ extraction complete")
    return True


def prepare_fixtures(force: bool = False) -> None:
    """Download + extract task fixtures when any are missing (or when forced).

    Non-fatal: logs a warning if some fixtures remain missing afterwards, since
    the archive may not cover every declared file and many tasks have none.
    """
    missing_before = _scan_missing_fixtures()

    if missing_before is None:
        log("  ⚠️  fixture scan unavailable; attempting download as precaution...")
    elif not missing_before and not force:
        log("  ✅ all declared task fixtures present; nothing to download")
        return
    elif missing_before:
        n_tasks = len(missing_before)
        n_files = sum(len(v) for v in missing_before.values())
        log(f"  {n_tasks} task(s) missing {n_files} fixture file(s); fetching "
            f"archive from Hugging Face...")
    else:
        log("  --fixtures forced; fetching archive from Hugging Face...")

    if not _download_fixtures_archive():
        log("  ⚠️  fixture download did not complete; affected tasks will be "
            "skipped at run time")
        return
    if not _extract_fixtures_archive():
        log("  ⚠️  fixture extraction failed; affected tasks will be skipped "
            "at run time")
        return

    missing_after = _scan_missing_fixtures()
    if missing_after is None:
        log("  ✅ extraction complete (post-scan unavailable; skipping verify)")
    elif missing_after:
        n_tasks = len(missing_after)
        log(f"  ⚠️  {n_tasks} task(s) still missing fixtures after extraction "
            f"(archive may not cover them):")
        for tyaml, files in list(missing_after.items())[:10]:
            tid = Path(tyaml).parent.name
            log(f"       {tid}: {', '.join(files)}")
        if n_tasks > 10:
            log(f"       ... and {n_tasks - 10} more")
    else:
        log("  ✅ all declared task fixtures present after extraction")


def verify_installation(config_path: str | Path | None = None):
    """Run basic verification checks."""
    log("Verifying installation...")
    errors = []
    resolved_config = resolve_openclaw_config_path(config_path)

    # Check ce-runner CLI
    try:
        result = run(["ce-runner", "--help"], check=False)
        if result.returncode == 0:
            log("  ✅ ce-runner CLI")
        else:
            errors.append("ce-runner CLI not working")
    except FileNotFoundError:
        errors.append("ce-runner not installed")

    # Check claw-eval CLI
    try:
        result = run(["claw-eval", "--help"], check=False)
        if result.returncode == 0:
            log("  ✅ claw-eval CLI")
        else:
            errors.append("claw-eval CLI not working")
    except FileNotFoundError:
        errors.append("claw-eval not installed")

    # Check openclaw gateway
    try:
        result = run(["openclaw", "gateway", "status"], check=False, env=_gateway_env(resolved_config))
        combined = (result.stdout or "") + "\n" + (result.stderr or "")
        if _gateway_status_is_running(combined):
            log("  ✅ openclaw gateway running")
        else:
            log("  ⚠️  openclaw gateway not running (start with: openclaw gateway start)")
    except FileNotFoundError:
        errors.append("openclaw not installed")

    # Check Docker
    try:
        result = run(["docker", "info"], check=False)
        if result.returncode == 0:
            log("  ✅ Docker running")
        else:
            errors.append("Docker daemon is not running (run `docker info` to verify)")
    except FileNotFoundError:
        errors.append("Docker not installed")

    # Check environment
    env_check = REPO_ROOT / "scripts" / "check_openclaw_env.py"
    if env_check.exists():
        result = run(
            [sys.executable, str(env_check), "--config", str(resolved_config)],
            check=False,
        )
        if result.returncode == 0:
            log("  ✅ openclaw environment clean")
        else:
            log("  ⚠️  openclaw environment has artifacts (run cleanup first)")

    if errors:
        log(f"\n❌ {len(errors)} error(s):")
        for e in errors:
            log(f"  - {e}")
        sys.exit(1)
    else:
        log("\n✅ Setup complete!")


_CLAWEVAL_MCP_PREFIXES = ("claw-eval-", "ce-mock-", "ce-sb-")


def _is_claweval_mcp_server(key: object) -> bool:
    """Return True when *key* names a ce-runner MCP server (case-insensitive)."""
    return isinstance(key, str) and key.lower().startswith(_CLAWEVAL_MCP_PREFIXES)


def _list_dir_entries(directory: Path) -> tuple[list[Path], str | None]:
    """Return sorted child paths or an error string when listing fails."""
    try:
        return sorted(directory.iterdir()), None
    except OSError as exc:
        return [], f"cannot inspect directory {directory}: {exc}"


def _residual_artifact_errors(
    resolved_config: Path, config_suffix: str
) -> list[str]:
    """Return residual ce-runner artifacts in config and OpenClaw state dir."""
    errors: list[str] = []
    openclaw_dir = resolved_config.parent
    fix_hint = f"Fix: python scripts/check_openclaw_env.py{config_suffix} --fix"

    if resolved_config.exists():
        try:
            with open(resolved_config, encoding="utf-8-sig") as f:
                oc_config = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeError, RecursionError):
            oc_config = None
        if isinstance(oc_config, dict):
            agents_section = oc_config.get("agents")
            agents_list = (
                agents_section.get("list", [])
                if isinstance(agents_section, dict)
                else []
            )
            if not isinstance(agents_list, list):
                agents_list = []
            leftover_agents = [
                a["id"]
                for a in agents_list
                if isinstance(a, dict)
                and isinstance(a.get("id"), str)
                and a["id"].lower().startswith("claweval-")
            ]
            if leftover_agents:
                errors.append(
                    f"Residual claweval agents: {leftover_agents}. {fix_hint}"
                )
            mcp_section = oc_config.get("mcp")
            servers = (
                mcp_section.get("servers", {})
                if isinstance(mcp_section, dict)
                else {}
            )
            if not isinstance(servers, dict):
                servers = {}
            leftover_servers = [k for k in servers if _is_claweval_mcp_server(k)]
            if leftover_servers:
                errors.append(
                    f"Residual MCP servers: {leftover_servers}. {fix_hint}"
                )

    if openclaw_dir.is_dir():
        entries, err = _list_dir_entries(openclaw_dir)
        if err is not None:
            errors.append(err)
        leftover_dirs = [
            d for d in entries if d.name.lower().startswith("workspace-claweval-")
        ]
        if leftover_dirs:
            errors.append(
                f"Residual workspace dirs: {len(leftover_dirs)} found. {fix_hint}"
            )

    agents_dir = openclaw_dir / "agents"
    if agents_dir.is_dir():
        entries, err = _list_dir_entries(agents_dir)
        if err is not None:
            errors.append(err)
        leftover_agent_dirs = [
            d for d in entries if d.name.lower().startswith("claweval-")
        ]
        if leftover_agent_dirs:
            errors.append(
                f"Residual agent dirs: {len(leftover_agent_dirs)} found. {fix_hint}"
            )

    mcporter_dir = openclaw_dir / "mcporter"
    if mcporter_dir.is_dir():
        entries, err = _list_dir_entries(mcporter_dir)
        if err is not None:
            errors.append(err)
        leftover_mcporter = [
            f
            for f in entries
            if f.name.lower().startswith("claw-eval-")
            and f.name.lower().endswith(".json")
        ]
        if leftover_mcporter:
            errors.append(
                f"Residual mcporter configs: {len(leftover_mcporter)} found. {fix_hint}"
            )

    return errors


def _has_config_value(value: object) -> bool:
    """Match ce_runner._common.clean_config_value without importing the runner during setup."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, int) and not isinstance(value, bool)


def run_check_mode(config_path: str | Path | None = None):
    """Read-only environment validation: pass = ce-runner batch will work.

    Checks every condition that would cause a batch run to fail, without
    modifying any state. Exit 0 on success, exit 1 with details on failure.
    """
    _configure_stdio_safe()
    import importlib
    import socket

    try:
        resolved_config = validate_openclaw_config_path(config_path)
    except ValueError as exc:
        print(f"[setup] ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    config_suffix = (
        f" --config {shlex.quote(str(resolved_config))}"
        if config_path is not None
        else ""
    )

    print("=" * 60)
    print("  ce-runner Environment Check (read-only)")
    print("=" * 60)
    print()

    errors: list[str] = []
    warnings: list[str] = []

    # ── 1. Prerequisites (same as setup Step 1) ──────────────────────────
    log("Checking prerequisites...")
    prereq_errs, prereq_warns = check_prerequisites()
    errors.extend(prereq_errs)
    warnings.extend(prereq_warns)
    if not prereq_errs:
        log("  ✅ Prerequisites met")
    print()

    # ── 2. claw-eval sources present ──────────────────────────────────────
    log("Checking claw-eval sources...")
    if not (CLAW_EVAL_DIR / "pyproject.toml").exists():
        errors.append(
            f"claw-eval not fetched: {CLAW_EVAL_DIR}/pyproject.toml missing. "
            f"Fix: rerun scripts/setup_env.py"
        )
    else:
        tasks_dir = CLAW_EVAL_DIR / "tasks"
        if not tasks_dir.exists() or not list(tasks_dir.glob("*/task.yaml")):
            errors.append(f"No tasks found in {tasks_dir}")
        else:
            log("  ✅ claw-eval sources populated")
    print()

    # ── 2b. Task fixtures present (warning only) ──────────────────────────
    # Missing fixtures are non-fatal: the batch runner skips affected tasks.
    log("Checking task fixtures...")
    if CLAW_EVAL_TASKS_DIR.exists():
        missing = _scan_missing_fixtures()
        if missing is None:
            warnings.append(
                "fixture scan unavailable (import failed); cannot verify. "
                "Fix: python scripts/setup_env.py --fixtures"
            )
            log("  ⚠️  fixture scan unavailable")
        elif missing:
            n_tasks = len(missing)
            n_files = sum(len(v) for v in missing.values())
            warnings.append(
                f"{n_tasks} task(s) missing {n_files} fixture file(s); those "
                f"tasks will be skipped at run time. "
                f"Fix: python scripts/setup_env.py --fixtures"
            )
            log(f"  ⚠️  {n_tasks} task(s) missing fixtures")
        else:
            log("  ✅ all declared task fixtures present")
    else:
        log("  (skipped — submodule tasks dir not found)")
    print()

    # ── 3. Python dependencies importable ─────────────────────────────────
    log("Checking Python dependencies...")
    required_modules = [
        ("yaml", "pip install -e ."),
        ("httpx", "pip install -e ."),
        ("fastapi", "pip install -e ."),
        ("uvicorn", "pip install -e ."),
        ("docker", "pip install -e ."),
        ("openai", "pip install -e ."),
        ("mcp", "pip install -e ."),
        ("pydantic", "pip install -e claw-eval[mock,sandbox]"),
    ]
    for mod, fix in required_modules:
        try:
            importlib.import_module(mod)
        except ImportError:
            errors.append(f"Python module '{mod}' not importable. Fix: {fix}")
    if not any("module" in e for e in errors):
        log("  ✅ Python dependencies importable")
    print()

    # ── 4. CLIs installed ─────────────────────────────────────────────────
    log("Checking CLI tools...")
    if not shutil.which("ce-runner"):
        errors.append("ce-runner CLI not installed. Fix: pip install -e .")
    else:
        log("  ✅ ce-runner CLI")
    if not shutil.which("claw-eval"):
        errors.append("claw-eval CLI not installed. Fix: pip install -e claw-eval[mock,sandbox]")
    else:
        log("  ✅ claw-eval CLI")
    print()

    # ── 5. openclaw config well-formed ────────────────────────────────────
    log("Checking openclaw config...")
    if not resolved_config.exists():
        errors.append(
            f"openclaw config not found: {resolved_config}. "
            f"Fix: run 'openclaw' once, then python scripts/configure_openclaw.py"
            f"{config_suffix}"
        )
    else:
        try:
            with open(resolved_config, encoding="utf-8-sig") as f:
                oc_config = json.load(f)
            cfg_errors: list[str] = []
            if not isinstance(oc_config, dict):
                cfg_errors.append("openclaw.json root must be a JSON object")
            else:
                gateway = oc_config.get("gateway")
                gateway = gateway if isinstance(gateway, dict) else {}
                if "port" not in gateway or gateway.get("port") is None:
                    cfg_errors.append("openclaw.json missing gateway.port")
                else:
                    port = gateway.get("port")
                    if (
                        isinstance(port, bool)
                        or not isinstance(port, int)
                        or not (1 <= port <= 65535)
                    ):
                        cfg_errors.append(
                            "openclaw.json gateway.port must be an integer "
                            "between 1 and 65535"
                        )
                auth = gateway.get("auth")
                auth = auth if isinstance(auth, dict) else {}
                # Match ce_runner.agent._gateway_credentials even when /health succeeds.
                token = auth.get("token")
                if not token:
                    cfg_errors.append("openclaw.json missing gateway.auth.token")
                elif not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
                    cfg_errors.append(
                        "openclaw.json gateway.auth.token must be a nonempty visible ASCII token"
                    )
                http_cfg = gateway.get("http")
                http_cfg = http_cfg if isinstance(http_cfg, dict) else {}
                endpoints = http_cfg.get("endpoints")
                endpoints = endpoints if isinstance(endpoints, dict) else {}
                cc = endpoints.get("chatCompletions")
                cc = cc if isinstance(cc, dict) else {}
                if cc.get("enabled") is not True:
                    cfg_errors.append(
                        "gateway.http.endpoints.chatCompletions.enabled not set. "
                        f"Fix: python scripts/configure_openclaw.py{config_suffix}"
                    )
            errors.extend(cfg_errors)
            if not cfg_errors:
                log("  ✅ openclaw config well-formed")
        except (json.JSONDecodeError, OSError, UnicodeError, RecursionError) as e:
            errors.append(f"openclaw config unreadable: {e}")
    print()

    # ── 6. openclaw plugins healthy (reuse preflight) ─────────────────────
    log("Checking openclaw plugins (doctor)...")
    # Import inline to avoid circular dep at script top-level
    sys.path.insert(0, str(REPO_ROOT / "src"))
    try:
        from ce_runner.preflight import check_openclaw_plugins, check_docker
    except ImportError:
        log("  (skipped — ce_runner not importable in this Python)")
        check_openclaw_plugins = None
        check_docker = None
    if check_openclaw_plugins:
        plugin_errs = _call_check_openclaw_plugins(
            check_openclaw_plugins, _gateway_env(resolved_config)
        )
        if plugin_errs:
            for pe in plugin_errs:
                errors.append(f"openclaw plugin: {pe}")
        else:
            log("  ✅ openclaw plugins healthy")
    print()

    # ── 7. Docker daemon reachable ────────────────────────────────────────
    log("Checking Docker daemon...")
    if check_docker:
        docker_errs = check_docker()
        if docker_errs:
            errors.extend(docker_errs)
        else:
            log("  ✅ Docker daemon reachable")
    else:
        log("  (skipped)")
    print()

    # ── 8. Sandbox image built ────────────────────────────────────────────
    log("Checking sandbox image...")
    sandbox_image = "claw-eval-agent:latest"
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", sandbox_image],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10,
        )
        if result.returncode != 0:
            errors.append(
                f"Sandbox image '{sandbox_image}' not found. "
                f"Fix: docker build -f claw-eval/Dockerfile.agent -t {sandbox_image} claw-eval/"
            )
        else:
            log(f"  ✅ Sandbox image '{sandbox_image}' exists")
    except FileNotFoundError:
        pass  # already caught by docker check
    except subprocess.TimeoutExpired:
        errors.append("docker image inspect timed out")
    print()

    # ── 9. Gateway running + healthy ──────────────────────────────────────
    log("Checking openclaw gateway...")
    if resolved_config.exists():
        try:
            with open(resolved_config, encoding="utf-8-sig") as f:
                oc_config = json.load(f)
            gateway = oc_config.get("gateway") if isinstance(oc_config, dict) else None
            port = gateway.get("port") if isinstance(gateway, dict) else None
            port_valid = (
                isinstance(port, int)
                and not isinstance(port, bool)
                and 1 <= port <= 65535
            )
            if port_valid:
                try:
                    import httpx
                except ImportError:
                    log("  (skipped gateway health check — httpx not available)")
                else:
                    try:
                        r = httpx.get(
                            f"http://127.0.0.1:{port}/health",
                            timeout=5,
                            trust_env=False,
                        )
                        if r.status_code == 200:
                            log(f"  ✅ Gateway healthy (port {port})")
                        else:
                            errors.append(
                                f"Gateway /health returned {r.status_code}. "
                                f"Fix: openclaw gateway restart"
                            )
                    except Exception as e:
                        errors.append(
                            f"Gateway unreachable at 127.0.0.1:{port}: {e}. "
                            f"Fix: openclaw gateway start"
                        )
        except (json.JSONDecodeError, OSError, UnicodeError, RecursionError):
            pass  # already reported above
    print()

    # ── 10. Model config complete ─────────────────────────────────────────
    log("Checking model config...")
    cfg_path = CLAW_EVAL_DIR / "config.yaml"
    if not cfg_path.exists():
        errors.append(f"{cfg_path} not found. Fix: python scripts/configure_model.py --api-key sk-XXX")
    else:
        try:
            import yaml as _yaml
            with open(cfg_path, encoding="utf-8") as f:
                loaded_yaml = _yaml.safe_load(f)
            if loaded_yaml is None:
                data = {}
            elif not isinstance(loaded_yaml, dict):
                errors.append(
                    f"Invalid model config root in {cfg_path}: expected mapping, "
                    f"got {type(loaded_yaml).__name__}"
                )
                data = None
            else:
                data = loaded_yaml

            if data is not None:
                model_cfg_errors: list[str] = []
                for role, env_prefix in [("model", "MODEL"), ("judge", "JUDGE")]:
                    raw_section = data.get(role)
                    if raw_section is not None and not isinstance(raw_section, dict):
                        model_cfg_errors.append(
                            f"{role} config invalid: expected mapping, "
                            f"got {type(raw_section).__name__}. "
                            f"Fix: python scripts/configure_model.py --api-key sk-XXX"
                        )
                        continue
                    section = raw_section if isinstance(raw_section, dict) else {}
                    fallbacks = {
                        "api_key": f"{env_prefix}_API_KEY",
                        "base_url": f"{env_prefix}_BASE_URL",
                        "model_id": "MODEL_ID" if role == "model" else "JUDGE_MODEL_ID",
                    }
                    missing = [
                        field
                        for field, variable in fallbacks.items()
                        if not _has_config_value(section.get(field))
                        and not _has_config_value(os.environ.get(variable))
                    ]
                    if missing:
                        model_cfg_errors.append(
                            f"{role} config missing: {missing}. "
                            f"Fix: python scripts/configure_model.py --api-key sk-XXX"
                        )
                errors.extend(model_cfg_errors)
                if not model_cfg_errors:
                    log("  ✅ Model + judge config complete")
        except Exception as e:
            errors.append(f"Cannot read {cfg_path}: {e}")
    print()

    # ── 11. Mock service ports free ───────────────────────────────────────
    log("Checking mock service ports (9100-9116)...")
    mock_ports = list(range(9100, 9117))
    occupied = []
    for port in mock_ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                occupied.append(port)
    if occupied:
        errors.append(
            f"Mock service ports occupied: {occupied}. "
            f"Fix: python scripts/check_openclaw_env.py{config_suffix} --fix"
        )
    else:
        log("  ✅ Mock service ports free")
    print()

    # ── 12. No residual ce-runner artifacts ───────────────────────────────
    log("Checking for residual artifacts...")
    residual_errors = _residual_artifact_errors(resolved_config, config_suffix)
    errors.extend(residual_errors)
    if not residual_errors:
        log("  ✅ No residual artifacts")
    print()

    # ── Summary ───────────────────────────────────────────────────────────
    print("=" * 60)
    if warnings:
        for w in warnings:
            log(f"  ⚠️  {w}")
    if errors:
        log(f"❌ CHECK FAILED — {len(errors)} issue(s):")
        for e in errors:
            log(f"  ✗ {e}")
        print()
        log(
            "Fix the issues above, then re-run: "
            f"python scripts/setup_env.py --check{config_suffix}"
        )
        sys.exit(1)
    else:
        log("✅ All checks passed — ce-runner is ready to run")
        sys.exit(0)


def main(config_path: str | Path | None = None):
    _configure_stdio_safe()
    try:
        config_path = validate_openclaw_config_path(config_path)
    except ValueError as exc:
        print(f"[setup] ERROR: {exc}", file=sys.stderr)
        sys.exit(2)

    print("=" * 60)
    print("  claw-eval + ce-runner Environment Setup")
    print("=" * 60)
    print()

    # Environment diagnostic summary
    log("Environment info:")
    log(f"  Python:      {sys.executable} ({sys.version.split()[0]})")
    log(f"  Platform:    {sys.platform}")
    log(f"  CWD:         {os.getcwd()}")
    log(f"  REPO_ROOT:   {REPO_ROOT}")
    log(f"  VENV_DIR:    {VENV_DIR} ({'exists' if VENV_DIR.exists() else 'not created'})")
    log(f"  VIRTUAL_ENV: {os.environ.get('VIRTUAL_ENV', '(unset)')}")
    log(f"  Verbose:     {VERBOSE}")
    log_verbose(f"  PATH: {os.environ.get('PATH', '(unset)')}")
    log_verbose(f"  sys.prefix: {sys.prefix}")
    print()

    setup_start = time.time()

    # Step 1: Check prerequisites
    log("Step 1: Checking prerequisites...")
    t0 = time.time()
    errors, warnings = check_prerequisites()
    if warnings:
        for w in warnings:
            log(f"  ⚠️  {w}")
    if errors:
        log(f"❌ {len(errors)} error(s):")
        for e in errors:
            log(f"  - {e}")
        sys.exit(1)
    log("  ✅ All prerequisites met")
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 2: Fetch claw-eval sources (clone + pinned checkout)
    log("Step 2: Fetch claw-eval sources...")
    t0 = time.time()
    init_submodules()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 3: Ensure uv is available (standalone binary)
    log("Step 3: Ensure uv package manager...")
    t0 = time.time()
    ensure_uv()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 4: Create virtual environment (uv venv)
    log("Step 4: Create/activate virtual environment...")
    t0 = time.time()
    create_venv()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 5: Python dependencies
    log("Step 5: Install Python dependencies...")
    t0 = time.time()
    setup_python_deps()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 6: openclaw config
    log("Step 6: Configure openclaw...")
    t0 = time.time()
    setup_openclaw_config(config_path=config_path)
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 7: ensure openclaw gateway is running
    log("Step 7: Ensure openclaw gateway...")
    t0 = time.time()
    ensure_openclaw_gateway(config_path=config_path)
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 8: configure model
    log("Step 8: Configure model...")
    t0 = time.time()
    setup_model_config()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 9: mcporter
    log("Step 9: Install mcporter...")
    t0 = time.time()
    setup_mcporter()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 10: Patch Dockerfile.agent to drop TUNA mirror
    log("Step 10: Patch Dockerfile.agent...")
    t0 = time.time()
    patch_dockerfile_remove_tuna_mirror()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 11: Build sandbox Docker image
    log("Step 11: Build sandbox Docker image...")
    t0 = time.time()
    setup_sandbox_image()
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 12: Download + extract task fixtures (videos, etc.)
    log("Step 12: Prepare task fixtures...")
    t0 = time.time()
    if "--skip-fixtures" in sys.argv:
        log("  --skip-fixtures set; skipping fixture download")
    else:
        prepare_fixtures(force="--fixtures" in sys.argv)
    log(f"  ({time.time() - t0:.1f}s)")
    print()

    # Step 13: Verify
    log("Step 13: Verify installation...")
    t0 = time.time()
    verify_installation(config_path=config_path)
    log(f"  ({time.time() - t0:.1f}s)")

    total = time.time() - setup_start
    print()
    log(f"Total setup time: {total:.1f}s")


if __name__ == "__main__":
    _configure_stdio_safe()
    cli = parse_cli_args(sys.argv[1:])
    if cli.help:
        print(__doc__)
        sys.exit(0)
    if cli.check:
        run_check_mode(config_path=cli.config)
    elif cli.fixtures:
        # Standalone fixture preparation: download + extract only.
        print("=" * 60)
        print("  claw-eval task fixtures")
        print("=" * 60)
        print()
        prepare_fixtures(force=True)
    else:
        main(config_path=cli.config)
