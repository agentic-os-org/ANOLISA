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

"""Pre-flight environment checks run before a batch starts.

These guard against intermittent production issues where the local
``openclaw`` install is broken (e.g. a plugin fails to load because of a
mangled ``node_modules`` tree) or the Docker daemon is unreachable. Either
condition makes every task run fail in confusing ways, so we detect them up
front and abort with an actionable message instead of burning a whole batch.

Design notes:
  - ``openclaw plugins doctor`` exit code is unreliable, so we parse its
    output for positive error signals. We only fail on an explicit error
    marker — never merely because a "success" string is absent — to avoid
    false positives that would needlessly block a healthy run.
  - We always check ``docker info`` because ce-runner now runs in
    always-sandbox mode, so Docker is unconditionally required.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .worker_paths import (
    has_control_chars,
    resolve_openclaw_config_target,
    validate_dir_path,
)

# Matches a per-plugin failure line from ``openclaw plugins doctor``, e.g.
#   - lmstudio [load]: No "exports" main defined in .../package.json
#     - foo [init]: boom
_PLUGIN_ERROR_RE = re.compile(
    r"^[ \t]*-[ \t]+(\S+)[ \t]+\[(load|init)\]:[ \t]*(.*)$",
    re.MULTILINE,
)

# Strips ANSI CSI/OSC color & terminal control sequences before pattern matching.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)

# Substrings that, if present in doctor output, indicate a broken install.
_FATAL_MARKERS = (
    "Plugin errors:",
    "Failed to start CLI:",
    "PluginLoadFailureError",
)
_PLUGIN_ERROR_COUNT_RE = re.compile(r"Plugin errors:[ \t]*(\d+)\b")

_DOCTOR_TIMEOUT = 30
_DOCKER_TIMEOUT = 15


def _clean_cli_output(text: str) -> str:
    """Strip ANSI escape sequences and normalize CRLF line endings."""
    return _ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def _openclaw_doctor_env(config_path: str | Path | None = None) -> dict[str, str]:
    """Return a child environment pinned to the resolved OpenClaw config."""
    resolved = resolve_openclaw_config_target(config_path, label="config_path")
    abs_cfg = os.path.abspath(resolved)
    env = os.environ.copy()
    env.pop("OPENCLAW_HOME", None)
    env.pop("OPENCLAW_PROFILE", None)
    env["OPENCLAW_CONFIG"] = abs_cfg
    env["OPENCLAW_CONFIG_PATH"] = abs_cfg
    env["OPENCLAW_STATE_DIR"] = os.path.dirname(abs_cfg)
    return env


def check_openclaw_plugins(
    env: Mapping[str, str] | None = None,
    config_path: str | Path | None = None,
) -> list[str]:
    """Run ``openclaw plugins doctor`` and report plugin load failures.

    When *env* is provided, pass a copy as the subprocess environment.
    Otherwise, pin ``OPENCLAW_CONFIG``, ``OPENCLAW_CONFIG_PATH``, and
    ``OPENCLAW_STATE_DIR`` to the resolved *config_path* (or ``OPENCLAW_CONFIG``
    / ``~/.openclaw/openclaw.json``) and strip inherited ``OPENCLAW_HOME`` and
    ``OPENCLAW_PROFILE`` so ``openclaw plugins doctor`` inspects the intended
    OpenClaw profile.
    Returns a list of human-readable error strings (empty when healthy).
    """
    if env is not None:
        doctor_env = dict(env)
    else:
        try:
            doctor_env = _openclaw_doctor_env(config_path)
        except ValueError as exc:
            return [f"invalid OpenClaw config path: {exc}"]

    try:
        proc = subprocess.run(
            ["openclaw", "plugins", "doctor"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_DOCTOR_TIMEOUT,
            env=doctor_env,
        )
    except FileNotFoundError:
        return ["'openclaw' command not found (is openclaw installed?)"]
    except subprocess.TimeoutExpired:
        return [f"'openclaw plugins doctor' timed out after {_DOCTOR_TIMEOUT}s"]
    except OSError as exc:
        return [f"failed to execute 'openclaw plugins doctor': {exc}"]

    output = _clean_cli_output((proc.stdout or "") + "\n" + (proc.stderr or ""))

    errors: list[str] = []
    for plugin, phase, msg in _PLUGIN_ERROR_RE.findall(output):
        detail = msg.strip()
        suffix = f": {detail}" if detail else ":"
        errors.append(f"plugin '{plugin}' failed to {phase}{suffix}")

    if not errors:
        # No structured plugin lines parsed, but a fatal marker may still
        # signal a broken install (e.g. CLI failed to start at all).
        for marker in _FATAL_MARKERS:
            if marker == "Plugin errors:":
                summary = _PLUGIN_ERROR_COUNT_RE.search(output)
                if summary and summary.group(1) == "0":
                    continue
            if marker in output:
                errors.append(f"openclaw reported '{marker.rstrip(':')}'")
                break

    return errors


def check_docker() -> list[str]:
    """Run ``docker info`` and report failures via exit code.

    Returns a list of human-readable error strings (empty when healthy).
    """
    try:
        proc = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_DOCKER_TIMEOUT,
        )
    except FileNotFoundError:
        return ["'docker' command not found (is Docker installed?)"]
    except subprocess.TimeoutExpired:
        return [f"'docker info' timed out after {_DOCKER_TIMEOUT}s"]
    except OSError as exc:
        return [f"failed to execute 'docker info': {exc}"]

    if proc.returncode != 0:
        combined = _clean_cli_output(proc.stderr or proc.stdout or "").strip()
        detail = [line.strip() for line in combined.splitlines() if line.strip()]
        tail = detail[-1] if detail else f"exit code {proc.returncode}"
        return [f"docker daemon not reachable: {tail}"]

    return []


def run_preflight_checks(
    config_path: str | Path | None = None,
) -> tuple[bool, list[str]]:
    """Run all pre-flight environment checks.

    When *config_path* is provided, forward it to ``check_openclaw_plugins()``
    so plugin diagnostics target that OpenClaw profile.
    Returns ``(ok, errors)`` where ``ok`` is True when the environment is
    healthy and ``errors`` is the aggregated list of problems found.
    """
    errors: list[str] = []
    if config_path is None:
        errors.extend(check_openclaw_plugins())
    else:
        errors.extend(check_openclaw_plugins(config_path=config_path))
    errors.extend(check_docker())
    return (not errors, errors)


def _resolve_project_root(task_dir: Path) -> Path:
    """Find the nearest ancestor of *task_dir* containing a ``tasks/`` subdir.

    Mirrors the project-root walk in
    ``SandboxRunner._inject_file_list`` so that cross-task fixture references
    (paths relative to the claw-eval root) resolve identically here. Falls
    back to the task dir's parent when no ``tasks/`` ancestor is found.
    """
    try:
        resolved = task_dir.resolve()
    except (OSError, RuntimeError, ValueError):
        return task_dir.parent
    project_root = resolved.parent  # fallback
    cur = resolved
    while cur.parent != cur:
        if (cur / "tasks").is_dir():
            return cur
        cur = cur.parent
    return project_root


def _resolve_fixture_path(base: Path, rel_path: str, allowed_root: Path) -> Path | None:
    """Resolve *base / rel_path* to a regular file within *allowed_root*.

    Returns ``None`` for blank or NUL-containing paths, absolute/drive/root
    paths, paths escaping *allowed_root*, non-regular files (directories,
    FIFOs, sockets), and paths that cannot be resolved (symlink loops,
    permission errors). Matches the paths the runner's file injection can
    read and the containment/regular-file rules used by the local grader
    file loader.
    """
    if not isinstance(rel_path, str) or not rel_path or has_control_chars(rel_path):
        return None
    try:
        rel = Path(rel_path)
    except (TypeError, ValueError):
        return None
    if rel.is_absolute() or rel.drive or rel.root:
        return None
    candidate = base / rel
    try:
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(allowed_root):
            return None
        if not resolved.is_file():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved


def _fixture_exists_within_root(base: Path, rel_path: str, allowed_root: Path) -> bool:
    """Return True if *base / rel_path* is a regular file within *allowed_root*."""
    return _resolve_fixture_path(base, rel_path, allowed_root) is not None


def _extract_declared_fixtures(ty: object) -> list[object]:
    """Safely extract declared sandbox/fixture entries from parsed task.yaml."""
    if not isinstance(ty, dict):
        return []
    raw_files = ty.get("sandbox_files")
    if not raw_files:
        env = ty.get("environment")
        if isinstance(env, dict):
            raw_files = env.get("fixtures")
    if not raw_files:
        return []
    if isinstance(raw_files, str):
        return [raw_files]
    if isinstance(raw_files, list):
        return raw_files
    return [raw_files]


def find_missing_fixtures(task_dirs: list[str]) -> dict[str, list[str]]:
    """Report declared ``sandbox_files`` that cannot be resolved on disk.

    For each task directory, resolves every declared sandbox file the same
    way ``SandboxRunner.inject_files`` does: using the declared name literally
    (no trimming), first relative to the task dir, then relative to the
    project root (the nearest ``tasks/`` ancestor). Also honours the legacy
    ``environment.fixtures`` fallback.

    Returns a mapping ``{task_yaml_path: [missing_rel_paths]}`` containing
    only tasks that have at least one unresolvable file. Only regular files
    inside the project root count as present; directories, FIFOs, escaping
    paths, and unresolvable paths are reported missing. Binary fixtures such
    as videos are not shipped in git, so a missing entry typically means the
    fixture archive has not been downloaded.
    """
    from ._common import load_task_yaml

    missing: dict[str, list[str]] = {}
    for td in task_dirs:
        task_yaml = os.path.join(td, "task.yaml")
        try:
            ty = load_task_yaml(task_yaml)
        except Exception:
            continue

        file_list = _extract_declared_fixtures(ty)
        if not file_list:
            continue

        task_root = Path(td)
        project_root = _resolve_project_root(task_root)
        try:
            allowed_root = project_root.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            allowed_root = project_root
        not_found: list[str] = []
        for entry in file_list:
            if not isinstance(entry, str) or not entry.strip():
                not_found.append(entry if isinstance(entry, str) else repr(entry))
                continue
            if (
                _fixture_exists_within_root(task_root, entry, allowed_root)
                or _fixture_exists_within_root(project_root, entry, allowed_root)
            ):
                continue
            not_found.append(entry)

        if not_found:
            missing[task_yaml] = not_found

    return missing


def find_missing_fixtures_in_tasks_dir(tasks_dir: Path | str) -> dict[str, list[str]]:
    """Return ``{task_yaml: [missing_rel_paths]}`` for every task under *tasks_dir*.

    This keeps setup-time fixture scanning on the same manifest parsing,
    whitespace handling, path-containment rules, and task-root validation as
    batch discovery and preflight.
    """
    from ._common import resolve_task_paths_within_root

    root = validate_dir_path(tasks_dir, label="tasks_dir", must_exist=False)
    try:
        manifests = sorted(root.glob("*/task.yaml"))
    except (OSError, ValueError):
        return {}
    task_dirs: list[str] = []
    for path in manifests:
        try:
            if not path.is_file():
                continue
            resolve_task_paths_within_root(root, path.parent)
        except (OSError, ValueError):
            continue
        task_dirs.append(str(path.parent))
    return find_missing_fixtures(task_dirs)
