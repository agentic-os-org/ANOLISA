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

"""OpenClaw sandbox management for per-instance local profiles."""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import math
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from swe_runner.agents.openclaw.client import _resolve_cli_executable
from swe_runner.agents.openclaw.config import (
    build_openclaw_profile_env,
    load_openclaw_config,
    resolve_openclaw_home_dir,
    resolve_openclaw_state_dir_from_env,
)
from swe_runner.common.commands import CommandResult, run_command
from swe_runner.common.dataset_json import loads_unique_json, unique_fields
from swe_runner.common.dataset_registry import expand_home_path
from swe_runner.common.link_ancestors import reject_linked_ancestors
from swe_runner.common.path_validation import (
    has_control_chars,
    is_link_or_junction,
    resolve_directory_path,
    resolve_file_path,
)

logger = logging.getLogger(__name__)

_TESTBED_ENV_BIN = "/opt/miniconda3/envs/testbed/bin"
_WORKSPACE_PATH = "/workspace"
_TESTBED_MOUNT_PATH = "/testbed"
_RUNNER_SUPPORT_DIR = "/workspace/.runner"
_HOST_TOKENLESS_BIN_DIR = Path("/usr/share/tokenless/bin")
_HOST_TOKENLESS_EXTRA_BIN_DIRS: tuple[Path, ...] | None = None
_HOST_OPENCLAW_EXTENSIONS_DIR: Path | None = None
_TOKENLESS_RUNTIME_BIN_DIR = f"{_RUNNER_SUPPORT_DIR}/tokenless/bin"
# RTK runs as `tokenless rtk`, so Tokenless is the only helper binary.
_TOKENLESS_BINARY_NAMES = ("tokenless",)
_TOKENLESS_PLUGIN_ID = "tokenless"
_HEADROOM_PLUGIN_ID = "headroom"
_PLUGIN_MANIFEST_NAME = "openclaw.plugin.json"
# OpenClaw allows one plugin at a time in this slot.
_CONTEXT_ENGINE_SLOT = "contextEngine"
_DEFAULT_PATH_SUFFIX = f"{_TESTBED_ENV_BIN}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_PYTEST_CACHE_DIR = "/tmp/swe-runner-pytest-cache"
_HYPOTHESIS_CACHE_DIR = "/tmp/swe-runner-hypothesis"
_AGENTS_FILE = "AGENTS.md"
_OPENCLAW_SANDBOX_SESSION_LABEL = "openclaw.sessionKey"
_SETUP_COMMAND = (
    f"mkdir -p {_PYTEST_CACHE_DIR} {_HYPOTHESIS_CACHE_DIR}/examples "
    "&& git config --global --add safe.directory /testbed || true"
)


def build_openclaw_agent_scope_key(agent_id: str) -> str:
    """Return the OpenClaw sandbox scope key used for agent-scoped local runs."""
    return f"agent:{agent_id}:main"


# Greedy decoding with a pinned seed makes runs byte-comparable, which is what a
# regression harness wants. Measuring run-to-run variance needs the opposite, so
# both values are overridable: at temperature 0 the seed is inert, meaning a
# variance study must raise the temperature rather than only vary the seed.
_DEFAULT_TEMPERATURE = 0
_DEFAULT_SEED = 42


def _validate_sampling_overrides(temperature: float | None, seed: int | None) -> None:
    if temperature is not None:
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not math.isfinite(temperature):
            raise RuntimeError(f"Invalid OpenClaw config: temperature must be a finite number, got {temperature!r}")
        if temperature < 0:
            raise RuntimeError(
                f"Invalid OpenClaw config: temperature must be a non-negative finite number, got {temperature!r}"
            )
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise RuntimeError(f"Invalid OpenClaw config: seed must be an integer, got {seed!r}")


def _openclaw_stability_params(temperature: float | None, seed: int | None) -> dict[str, object]:
    _validate_sampling_overrides(temperature, seed)
    return {
        "temperature": _DEFAULT_TEMPERATURE if temperature is None else temperature,
        "top_p": 1,
        "seed": _DEFAULT_SEED if seed is None else seed,
    }


def _apply_openclaw_stability_defaults(
    config: dict[str, object],
    *,
    temperature: float | None = None,
    seed: int | None = None,
) -> None:
    agents = config.setdefault("agents", {})
    if not isinstance(agents, dict):
        raise RuntimeError("Invalid OpenClaw config: agents must be an object")

    defaults = agents.setdefault("defaults", {})
    if not isinstance(defaults, dict):
        raise RuntimeError("Invalid OpenClaw config: agents.defaults must be an object")

    params = defaults.setdefault("params", {})
    if not isinstance(params, dict):
        raise RuntimeError("Invalid OpenClaw config: agents.defaults.params must be an object")

    extra_body = params.get("extra_body")
    if extra_body is not None and not isinstance(extra_body, dict):
        raise RuntimeError("Invalid OpenClaw config: agents.defaults.params.extra_body must be an object")

    if isinstance(extra_body, dict):
        extra_body.pop("enable_thinking", None)

    defaults.pop("thinkingDefault", None)
    defaults["skipBootstrap"] = True

    stability_params = _openclaw_stability_params(temperature, seed)
    for key, value in stability_params.items():
        params[key] = value


@dataclass(frozen=True)
class OpenClawSandboxSpec:
    """Static OpenClaw agent configuration for one SWE-bench instance."""

    agent_id: str
    image_name: str
    workspace_root: Path | str
    testbed_dir: Path | str
    agents_text: str | None = None


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_access_exec(path: Path) -> bool:
    try:
        return os.access(path, os.X_OK)
    except OSError:
        return False


def _safe_is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return False


def _safe_file_size(path: Path) -> int | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _normalized_binary_mode(source_mode: int | None) -> int:
    """Strip setuid/setgid/sticky bits and guarantee container-executable 0o755."""
    if source_mode is None:
        return 0o755
    return (stat.S_IMODE(source_mode) & 0o777) | 0o755


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _atomic_write_text(
    path: Path,
    content: str,
    *,
    preserve_mode: bool = False,
    default_mode: int = 0o644,
) -> None:
    """Atomically write UTF-8 text without following an existing symlink at *path*."""
    reject_linked_ancestors(path, label="output path")
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = default_mode
    if preserve_mode and os.name != "nt":
        try:
            if not path.is_symlink() and path.exists():
                target_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, target_mode)
        tmp_path.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _copy_binary_atomically(source: Path, target: Path) -> None:
    """Copy *source* into *target* via a staged temp file without following target symlinks."""
    reject_linked_ancestors(target, label="output path")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        source_stat: os.stat_result | None = None
        with source.open("rb") as src_handle, os.fdopen(fd, "wb") as dst_handle:
            with contextlib.suppress(OSError):
                source_stat = os.fstat(src_handle.fileno())
            shutil.copyfileobj(src_handle, dst_handle)
            dst_handle.flush()
            os.fsync(dst_handle.fileno())
        if source_stat is not None:
            with contextlib.suppress(OSError):
                os.utime(tmp_path, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        if os.name != "nt":
            normalized_mode = _normalized_binary_mode(source_stat.st_mode if source_stat is not None else None)
            os.chmod(tmp_path, normalized_mode)
        tmp_path.replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _write_agents(workspace: Path, agents_text: str | None) -> Path | None:
    if agents_text is None:
        return None
    agents_path = workspace / _AGENTS_FILE
    _atomic_write_text(agents_path, f"{agents_text.rstrip()}\n", default_mode=0o644)
    return agents_path


def _default_host_openclaw_home() -> Path | None:
    """Resolve the current user's home directory dynamically without falling back to '/'."""
    try:
        return resolve_openclaw_home_dir()
    except RuntimeError:
        return None


def _default_host_openclaw_extensions_dir() -> Path | None:
    if _HOST_OPENCLAW_EXTENSIONS_DIR is not None:
        return _HOST_OPENCLAW_EXTENSIONS_DIR
    home = _default_host_openclaw_home()
    return home / ".openclaw" / "extensions" if home is not None else None


def _default_host_tokenless_extra_bin_dirs() -> tuple[Path, ...]:
    if _HOST_TOKENLESS_EXTRA_BIN_DIRS is not None:
        return _HOST_TOKENLESS_EXTRA_BIN_DIRS
    home = _default_host_openclaw_home()
    if home is None:
        return ()
    return (
        home / ".local" / "bin",
        home / ".openclaw" / "extensions" / "tokenless" / "bin",
        home / ".openclaw" / "extensions" / "tokenless",
    )


def _host_openclaw_extensions_dirs() -> tuple[Path, ...]:
    """Extension roots to search: env-selected state dir first, then the default."""
    dirs: list[Path] = []
    env_state_dir = resolve_openclaw_state_dir_from_env()
    if env_state_dir is not None:
        dirs.append(env_state_dir / "extensions")
    default_extensions_dir = _default_host_openclaw_extensions_dir()
    if default_extensions_dir is not None and default_extensions_dir not in dirs:
        dirs.append(default_extensions_dir)
    return tuple(dirs)


def _host_tokenless_extra_bin_dirs() -> tuple[Path, ...]:
    dirs: list[Path] = []
    env_state_dir = resolve_openclaw_state_dir_from_env()
    if env_state_dir is not None:
        extensions_dir = env_state_dir / "extensions"
        dirs.extend((extensions_dir / _TOKENLESS_PLUGIN_ID / "bin", extensions_dir / _TOKENLESS_PLUGIN_ID))
    for candidate in _default_host_tokenless_extra_bin_dirs():
        if candidate not in dirs:
            dirs.append(candidate)
    return tuple(dirs)


def _iter_host_tokenless_binary_candidates(binary_name: str) -> Iterator[Path]:
    seen: set[Path] = set()

    path_match = shutil.which(binary_name)
    if path_match:
        candidate = Path(path_match)
        seen.add(candidate)
        yield candidate

    for candidate_dir in (_HOST_TOKENLESS_BIN_DIR, *_host_tokenless_extra_bin_dirs()):
        candidate = candidate_dir / binary_name
        if candidate not in seen:
            seen.add(candidate)
            yield candidate

    for extensions_dir in _host_openclaw_extensions_dirs():
        if not _safe_is_dir(extensions_dir):
            continue

        try:
            extension_entries = sorted(extensions_dir.iterdir())
        except OSError:
            continue

        for plugin_dir in extension_entries:
            if not _safe_is_dir(plugin_dir):
                continue
            for candidate in (plugin_dir / "bin" / binary_name, plugin_dir / binary_name):
                if candidate not in seen:
                    seen.add(candidate)
                    yield candidate


def _resolve_host_tokenless_binary(binary_name: str) -> Path:
    candidates = list(_iter_host_tokenless_binary_candidates(binary_name))
    for candidate in candidates:
        if _safe_is_file(candidate) and _safe_access_exec(candidate):
            return candidate

    searched = ", ".join(str(candidate) for candidate in candidates) or "<none>"
    raise RuntimeError(
        f"Executable Tokenless binary {binary_name!r} not found on host. "
        f"Ensure it is executable on PATH or in a known tokenless/OpenClaw plugin directory. Searched: {searched}"
    )


def _resolve_host_plugin_extension(plugin_id: str, cli_flag: str) -> Path:
    extension_dirs = [extensions_dir / plugin_id for extensions_dir in _host_openclaw_extensions_dirs()]
    for extension_dir in extension_dirs:
        if _safe_is_file(extension_dir / "openclaw.plugin.json") or _safe_is_file(extension_dir / "package.json"):
            return extension_dir

    searched = ", ".join(str(extension_dir) for extension_dir in extension_dirs) or "<none>"
    raise RuntimeError(
        f"OpenClaw plugin extension {plugin_id!r} not found on host: {searched}. "
        f"Install it before running with {cli_flag}."
    )


def _expose_plugin_extension(profile_dir: Path, plugin_id: str, cli_flag: str) -> None:
    """Link a requested host extension into the per-instance profile."""
    source = _safe_resolve(_resolve_host_plugin_extension(plugin_id, cli_flag))
    if source is None:
        raise RuntimeError(f"OpenClaw {plugin_id} extension path could not be resolved")
    target = profile_dir / "extensions" / plugin_id
    reject_linked_ancestors(target, label="OpenClaw extension path")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Cannot prepare OpenClaw extensions directory {target.parent}: {exc}") from exc

    if target.is_symlink():
        if _safe_resolve(target) == source:
            return
        raise RuntimeError(f"OpenClaw {plugin_id} extension link already points elsewhere: {target}")
    if os.path.lexists(target):
        raise RuntimeError(f"OpenClaw {plugin_id} extension path already exists and is not a symlink: {target}")

    try:
        target.symlink_to(source, target_is_directory=True)
    except FileExistsError as exc:
        if target.is_symlink() and _safe_resolve(target) == source:
            return
        raise RuntimeError(f"OpenClaw {plugin_id} extension path already exists: {target}") from exc
    logger.info("OPENCLAW_EXTENSION_LINKED plugin=%s source=%s target=%s", plugin_id, source, target)


def _tokenless_binary_record(binary_name: str, source: Path, target: Path) -> dict[str, object]:
    copied_size = _safe_file_size(target)
    return {
        "name": binary_name,
        "source": str(source),
        "source_exists": _safe_is_file(source),
        "source_is_symlink": _safe_is_symlink(source),
        "source_realpath": str(_safe_resolve(source) or source),
        "copied": str(target),
        "copied_exists": copied_size is not None,
        "copied_is_symlink": _safe_is_symlink(target),
        "copied_size": copied_size,
    }


def _make_tree_owner_writable(root: Path) -> None:
    """Grant owner rwx on real directories inside *root* without following symlinks."""
    if os.name == "nt":
        return
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            st = os.lstat(current)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        if (st.st_mode & 0o700) != 0o700:
            with contextlib.suppress(OSError):
                os.chmod(current, (st.st_mode & 0o777) | 0o700)
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
        except OSError:
            continue


def _remove_stale_tokenless_artifacts(workspace: Path) -> None:
    """Remove stale ``.runner/tokenless`` artifacts safely without following symlinks."""
    runner_dir = workspace / ".runner"
    try:
        runner_st = os.lstat(runner_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"Failed to inspect OpenClaw runner directory {runner_dir}: {exc}") from exc

    if stat.S_ISLNK(runner_st.st_mode) or is_link_or_junction(runner_dir):
        logger.warning("OPENCLAW_STALE_TOKENLESS_SKIPPED_SYMLINK path=%s", runner_dir)
        return
    if not stat.S_ISDIR(runner_st.st_mode):
        return

    tokenless_root = runner_dir / _TOKENLESS_PLUGIN_ID
    try:
        st = os.lstat(tokenless_root)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"Failed to inspect stale OpenClaw tokenless path {tokenless_root}: {exc}") from exc

    try:
        if stat.S_ISLNK(st.st_mode):
            tokenless_root.unlink(missing_ok=True)
        elif is_link_or_junction(tokenless_root):
            tokenless_root.rmdir()
        elif not stat.S_ISDIR(st.st_mode):
            tokenless_root.unlink(missing_ok=True)
        else:
            try:
                shutil.rmtree(tokenless_root)
            except PermissionError:
                _make_tree_owner_writable(tokenless_root)
                shutil.rmtree(tokenless_root)
    except OSError as exc:
        raise RuntimeError(f"Failed to remove stale OpenClaw tokenless artifacts at {tokenless_root}: {exc}") from exc

    logger.info("OPENCLAW_STALE_TOKENLESS_REMOVED path=%s", tokenless_root)


def _inject_tokenless_binaries(workspace: Path) -> None:
    sources = {name: _resolve_host_tokenless_binary(name) for name in _TOKENLESS_BINARY_NAMES}
    tokenless_root = workspace / ".runner" / "tokenless"
    tokenless_target = tokenless_root / "bin"
    reject_linked_ancestors(tokenless_target, label="OpenClaw tokenless target")
    tokenless_target.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = []

    for binary_name, source in sources.items():
        logger.info("OPENCLAW_TOKENLESS_BINARY_RESOLVED name=%s path=%s", binary_name, source)
        target = tokenless_target / binary_name
        _copy_binary_atomically(source, target)
        records.append(_tokenless_binary_record(binary_name, source, target))

    _write_json_atomic(
        tokenless_root / "injection.json",
        {"schema_version": 1, "binaries": records},
        context="OpenClaw tokenless injection manifest",
        default_mode=0o644,
    )


def _serialize_strict_json(payload: dict[str, object], *, context: str) -> str:
    try:
        return json.dumps(payload, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Invalid {context}: non-JSON-compliant value: {exc}") from exc


def _write_json_atomic(
    path: Path,
    payload: dict[str, object],
    *,
    context: str = "OpenClaw config",
    preserve_mode: bool = False,
    default_mode: int = 0o644,
) -> None:
    """Serialize strict JSON and replace ``path`` atomically via a unique sibling temp file."""
    serialized = _serialize_strict_json(payload, context=context)
    _atomic_write_text(path, serialized, preserve_mode=preserve_mode, default_mode=default_mode)


def _plugins_section(config: dict[str, object]) -> dict[str, object]:
    plugins = config.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins must be an object")
    return plugins


def _plugin_list(section: dict[str, object], key: str) -> list[str]:
    values = section.get(key, [])
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        field = "load.paths" if key == "paths" else key
        raise RuntimeError(f"Invalid OpenClaw config: plugins.{field} must be an array of strings")
    return values


def _enable_plugin(config: dict[str, object], plugin_id: str) -> dict[str, object]:
    plugins = _plugins_section(config)

    entries = plugins.setdefault("entries", {})
    if not isinstance(entries, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.entries must be an object")
    entry = entries.setdefault(plugin_id, {})
    if not isinstance(entry, dict):
        raise RuntimeError(f"Invalid OpenClaw config: plugins.entries.{plugin_id} must be an object")
    entry["enabled"] = True

    allowed = _plugin_list(plugins, "allow")
    if "allow" in plugins and plugin_id not in allowed:
        allowed.append(plugin_id)
    denied = _plugin_list(plugins, "deny")
    denied[:] = [item for item in denied if item != plugin_id]
    return entry


def _request_verbose_markers(entry: dict[str, object]) -> None:
    """Turn on the stdout markers the tokenless activation evidence reads.

    The plugin prints its registration line and its per-call rewrite and
    optimization lines only when ``verbose`` is set, so without it every run
    reads as weak evidence whether or not the plugin acted.
    """
    plugin_config = entry.setdefault("config", {})
    if not isinstance(plugin_config, dict):
        raise RuntimeError(f"Invalid OpenClaw config: plugins.entries.{_TOKENLESS_PLUGIN_ID}.config must be an object")
    plugin_config["verbose"] = True


def _read_plugin_manifest_id(manifest: Path) -> str | None:
    """Return the plugin ``id`` from a JSON or JSON5 ``openclaw.plugin.json`` manifest."""
    if not _safe_is_file(manifest):
        return None
    try:
        raw_text = manifest.read_text(encoding="utf-8-sig")
        try:
            data = loads_unique_json(raw_text, source=str(manifest), decoder=json.loads)
        except json.JSONDecodeError:
            import json5

            data = json5.loads(
                raw_text,
                allow_duplicate_keys=False,
                object_pairs_hook=lambda pairs: unique_fields(pairs, str(manifest)),
            )
    except (OSError, ValueError, RecursionError, RuntimeError):
        return None
    if isinstance(data, dict):
        plugin_id = data.get("id")
        if isinstance(plugin_id, str) and plugin_id.strip():
            return plugin_id.strip()
    return None


def _manifest_for_load_path(path: Path) -> Path:
    if _safe_is_dir(path):
        return path / _PLUGIN_MANIFEST_NAME
    if path.name == _PLUGIN_MANIFEST_NAME:
        return path
    return path.parent / _PLUGIN_MANIFEST_NAME


def _load_path_plugin_id(raw: str) -> str:
    """Recognize a direct plugin path, entry file, manifest path, or aliased checkout."""
    path = Path(raw)
    if path.name in (_TOKENLESS_PLUGIN_ID, _HEADROOM_PLUGIN_ID):
        return path.name
    # Preserve unrelated paths even if their manifests are unreadable.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        path = expand_home_path(raw)
        is_dir = _safe_is_dir(path)
        manifest_id = _read_plugin_manifest_id(_manifest_for_load_path(path))
        if manifest_id is not None:
            return manifest_id
        if not is_dir and _safe_is_symlink(path):
            resolved = _safe_resolve(path)
            if resolved is not None and resolved != path:
                resolved_id = _read_plugin_manifest_id(_manifest_for_load_path(resolved))
                if resolved_id is not None:
                    return resolved_id
        return path.name if is_dir else path.stem
    return path.name


def _configure_arm_plugins(config: dict[str, object], *, tokenless: bool, headroom: bool) -> None:
    """Apply the same plugin selection during staged validation and profile setup."""
    if "plugins" not in config and not tokenless and not headroom:
        return
    plugins = _plugins_section(config)
    entries = plugins.get("entries", {})
    if not isinstance(entries, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.entries must be an object")
    load = plugins.get("load", {})
    if not isinstance(load, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.load must be an object")
    paths = _plugin_list(load, "paths")
    allowed = _plugin_list(plugins, "allow")
    denied = _plugin_list(plugins, "deny")
    slots = plugins.get("slots", {})
    if slots is None:
        slots = {}
    if not isinstance(slots, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.slots must be an object")

    # Omitting the extension symlink alone cannot prevent loading from a host path.
    requested = {_TOKENLESS_PLUGIN_ID: tokenless, _HEADROOM_PLUGIN_ID: headroom}
    path_ids = {path: _load_path_plugin_id(path) for path in paths} if not all(requested.values()) else {}
    inherited = set(entries).union(allowed, denied, path_ids.values())

    # Headroom replaces the host engine. Other arms must not inherit any engine.
    if headroom:
        released = slots.get(_CONTEXT_ENGINE_SLOT)
    else:
        released = slots.pop(_CONTEXT_ENGINE_SLOT, None)
        if released is not None:
            logger.info("OPENCLAW_CONTEXT_ENGINE_SLOT_RELEASED inherited=%s", released)
    if isinstance(released, str) and released in requested:
        inherited.add(released)

    for plugin_id, enabled in requested.items():
        if enabled or plugin_id not in inherited:
            continue
        if plugin_id in entries:
            entry = entries[plugin_id]
            if not isinstance(entry, dict):
                raise RuntimeError(f"Invalid OpenClaw config: plugins.entries.{plugin_id} must be an object")
            entry["enabled"] = False
        allowed[:] = [item for item in allowed if item != plugin_id]
        paths[:] = [path for path in paths if path_ids[path] != plugin_id]
        # Block auto-discovery even when filtering leaves the allowlist empty.
        denied[:] = [item for item in denied if item != plugin_id]
        denied.append(plugin_id)
        plugins["deny"] = denied

    if tokenless:
        _request_verbose_markers(_enable_plugin(config, _TOKENLESS_PLUGIN_ID))
    if headroom:
        _enable_plugin(config, _HEADROOM_PLUGIN_ID)
        slots[_CONTEXT_ENGINE_SLOT] = _HEADROOM_PLUGIN_ID
        plugins["slots"] = slots


_MAX_AGENT_ID_BYTES = 255


def _has_control_char(value: str) -> bool:
    """Return True when *value* contains a Unicode ``Cc`` control character."""
    return has_control_chars(value)


def _validate_agent_id(agent_id: object) -> None:
    if not isinstance(agent_id, str):
        raise RuntimeError(f"Invalid OpenClaw sandbox agent_id: {agent_id!r}")
    if (
        not agent_id.strip()
        or agent_id.strip() != agent_id
        or any(ch.isspace() or ch in ":/\\" for ch in agent_id)
        or _has_control_char(agent_id)
        or len(agent_id.encode("utf-8")) > _MAX_AGENT_ID_BYTES
    ):
        raise RuntimeError(f"Invalid OpenClaw sandbox agent_id: {agent_id!r}")


def _validate_image_name(image_name: object) -> None:
    if not isinstance(image_name, str):
        raise RuntimeError(f"Invalid OpenClaw sandbox image_name: {image_name!r}")
    if (
        not image_name.strip()
        or any(ch.isspace() for ch in image_name)
        or _has_control_char(image_name)
    ):
        raise RuntimeError(f"Invalid OpenClaw sandbox image_name: {image_name!r}")


def _has_unsafe_docker_bind_colon(path: Path) -> bool:
    """Return True when *path* contains a colon that would corrupt a Docker bind spec."""
    raw = str(path)
    if os.name == "nt":
        normalized = raw[4:] if raw.startswith("\\\\?\\") else raw
        remainder = (
            normalized[2:]
            if len(normalized) >= 2 and normalized[0].isalpha() and normalized[1] == ":"
            else normalized
        )
        return ":" in remainder
    return ":" in raw


def _validate_sandbox_spec(spec: OpenClawSandboxSpec) -> tuple[Path, Path]:
    _validate_agent_id(spec.agent_id)
    _validate_image_name(spec.image_name)
    workspace_root = resolve_directory_path(spec.workspace_root, label="workspace_root")
    if os.path.lexists(workspace_root) and not _safe_is_dir(workspace_root):
        raise RuntimeError(f"OpenClaw workspace_root exists and is not a directory: {workspace_root}")
    testbed_dir = resolve_directory_path(spec.testbed_dir, label="testbed_dir")
    if _has_unsafe_docker_bind_colon(testbed_dir):
        raise RuntimeError(
            f"Invalid OpenClaw sandbox testbed_dir: Docker bind source must not contain ':': {testbed_dir}"
        )
    if not _safe_is_dir(testbed_dir):
        raise RuntimeError(f"OpenClaw testbed bind source does not exist: {testbed_dir}")
    return workspace_root, testbed_dir


def _ensure_agent_list(config: dict[str, object]) -> list[object]:
    agents = config.setdefault("agents", {})
    if not isinstance(agents, dict):
        raise RuntimeError("Invalid OpenClaw config: agents must be an object")
    agent_list = agents.setdefault("list", [])
    if not isinstance(agent_list, list):
        raise RuntimeError("Invalid OpenClaw config: agents.list must be an array")
    return agent_list


def validate_staged_openclaw_profile(
    staged_dir: Path | str,
    *,
    tokenless: bool = False,
    headroom: bool = False,
    temperature: float | None = None,
    seed: int | None = None,
) -> None:
    """Validate staged profile config and host prerequisites before replacing an active profile."""
    resolved_staged_dir = resolve_directory_path(staged_dir, label="staged_dir")
    config = copy.deepcopy(load_openclaw_config(resolved_staged_dir / "openclaw.json"))
    _ensure_agent_list(config)
    _apply_openclaw_stability_defaults(config, temperature=temperature, seed=seed)
    _configure_arm_plugins(config, tokenless=tokenless, headroom=headroom)
    _serialize_strict_json(config, context="OpenClaw config")

    if tokenless:
        _resolve_host_plugin_extension(_TOKENLESS_PLUGIN_ID, "--tokenless")
        for binary_name in _TOKENLESS_BINARY_NAMES:
            _resolve_host_tokenless_binary(binary_name)
    if headroom:
        _resolve_host_plugin_extension(_HEADROOM_PLUGIN_ID, "--headroom")


# Subprocess bounds: these calls run while preparing sandboxes and inside
# the cleanup callback (remove_agent_containers runs in prepared.cleanup()),
# so an unresponsive CLI or docker daemon must fail the instance visibly
# instead of hanging the whole batch forever. Mirrors env_checks (5s) and
# workspace docker exec (60s).
_SANDBOX_DOCKER_TIMEOUT_SECONDS = 30
_SANDBOX_RECREATE_TIMEOUT_SECONDS = 120
_SANDBOX_EXPLAIN_TIMEOUT_SECONDS = 60
_MAX_SANDBOX_PARTIAL_OUTPUT_CHARS = 4096


def _format_sandbox_command_error(subcommand: str, agent_id: str, result: CommandResult) -> str:
    """Build a concise failure diagnostic for a nonzero OpenClaw sandbox CLI exit."""
    detail = result.stderr.strip() or result.stdout.strip()
    prefix = f"OpenClaw sandbox {subcommand} failed for {agent_id} (exit code {result.returncode})"
    return f"{prefix}: {detail}" if detail else prefix


def _decode_partial_stream(stream: object) -> str:
    if isinstance(stream, (bytes, bytearray)):
        return bytes(stream).decode("utf-8", errors="replace").strip()
    if isinstance(stream, str):
        return stream.strip()
    return ""


def _truncate_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"... [truncated {omitted} chars] {text[-limit:]}"


def _format_sandbox_timeout_error(
    subcommand: str,
    agent_id: str,
    default_timeout: int | float,
    exc: subprocess.TimeoutExpired,
) -> str:
    """Build a structured timeout diagnostic with bounded decoded partial output."""
    raw_timeout = exc.timeout
    if (
        isinstance(raw_timeout, (int, float))
        and not isinstance(raw_timeout, bool)
        and math.isfinite(raw_timeout)
        and raw_timeout > 0
    ):
        timeout_value: int | float = (
            int(raw_timeout) if isinstance(raw_timeout, float) and raw_timeout.is_integer() else raw_timeout
        )
    else:
        timeout_value = default_timeout

    stderr_text = _decode_partial_stream(exc.stderr)
    stdout_text = _decode_partial_stream(exc.stdout)
    parts: list[str] = []
    if stderr_text and stdout_text:
        per_stream_limit = _MAX_SANDBOX_PARTIAL_OUTPUT_CHARS // 2
        parts.append(f"stderr={_truncate_tail(stderr_text, per_stream_limit)}")
        parts.append(f"stdout={_truncate_tail(stdout_text, per_stream_limit)}")
    elif stderr_text:
        parts.append(f"stderr={_truncate_tail(stderr_text, _MAX_SANDBOX_PARTIAL_OUTPUT_CHARS)}")
    elif stdout_text:
        parts.append(f"stdout={_truncate_tail(stdout_text, _MAX_SANDBOX_PARTIAL_OUTPUT_CHARS)}")

    prefix = f"OpenClaw sandbox {subcommand} timed out for {agent_id} after {timeout_value}s"
    if not parts:
        return prefix
    return f"{prefix}: {'; '.join(parts)}"


def _format_sandbox_os_error(subcommand: str, agent_id: str, cli_path: str, exc: OSError) -> str:
    """Build a structured diagnostic when executing the OpenClaw CLI raises OSError."""
    return f"OpenClaw sandbox {subcommand} failed to execute '{cli_path}' for {agent_id}: {exc}"


def _extract_sandbox_explain_json(stdout: str, *, agent_id: str) -> dict[str, object]:
    """Extract a single JSON object from ``openclaw sandbox explain --json`` stdout.

    Strips an optional UTF-8 BOM and ignores leading/trailing non-JSON log lines
    (such as ``[tokenless] OpenClaw plugin registered`` printed when verbose
    plugin markers are enabled), while rejecting empty, malformed, non-object,
    or ambiguous multi-object payloads.
    """
    text = stdout.removeprefix("\ufeff")
    stripped = text.strip()
    if not stripped:
        raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}")

    try:
        direct = loads_unique_json(stripped, source="sandbox explain", decoder=json.loads)
    except RecursionError as exc:
        raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}") from exc
    except json.JSONDecodeError:
        pass
    except ValueError as exc:
        raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}") from exc
    else:
        if isinstance(direct, dict):
            return direct
        raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}")

    decoder = json.JSONDecoder(object_pairs_hook=lambda pairs: unique_fields(pairs, "sandbox explain"))
    objects: list[dict[str, object]] = []
    pos = 0
    length = len(text)
    while pos < length:
        newline_idx = text.find("\n", pos)
        line_end = length if newline_idx == -1 else newline_idx
        line = text[pos:line_end]
        lstrip_len = len(line) - len(line.lstrip("\ufeff \t"))
        brace_idx = pos + lstrip_len
        if brace_idx < line_end and text[brace_idx] == "{":
            try:
                parsed, end = decoder.raw_decode(text, brace_idx)
            except RecursionError as exc:
                raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}") from exc
            except json.JSONDecodeError:
                pos = line_end + 1
                continue
            except ValueError as exc:
                raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}") from exc

            next_nl = text.find("\n", end)
            tail_end = length if next_nl == -1 else next_nl
            if text[end:tail_end].strip(" \t\r"):
                raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}")
            if isinstance(parsed, dict):
                objects.append(parsed)
                if len(objects) > 1:
                    raise RuntimeError(
                        f"OpenClaw sandbox explain returned invalid JSON for {agent_id}: "
                        "multiple JSON objects in stdout"
                    )
            pos = tail_end + 1
            continue
        pos = line_end + 1

    if len(objects) != 1:
        raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {agent_id}")
    return objects[0]


def _validate_explained_sandbox_config(sandbox: object, *, agent_id: str) -> None:
    """Reject explicit disabled sandbox.mode or non-docker sandbox.backend when present."""
    if not isinstance(sandbox, dict):
        return
    if "mode" in sandbox:
        mode = sandbox["mode"]
        if (
            mode is False
            or mode is None
            or (isinstance(mode, str) and mode.strip().lower() in ("off", "none", ""))
            or (not isinstance(mode, str) and mode is not True)
        ):
            raise RuntimeError(
                f"OpenClaw sandbox explain reported disabled or invalid sandbox.mode for {agent_id}: {mode!r}"
            )
    if "backend" in sandbox:
        backend = sandbox["backend"]
        if not isinstance(backend, str) or backend != "docker":
            raise RuntimeError(
                f"OpenClaw sandbox explain reported unsupported sandbox.backend "
                f"for {agent_id}: {backend!r} (expected 'docker')"
            )


class OpenClawSandboxManager:
    """Configure one sandbox agent inside one per-instance OpenClaw profile."""

    def __init__(
        self,
        *,
        config_path: Path | str,
        profile: str,
        cli_path: str | Path = "openclaw",
        tokenless: bool = False,
        headroom: bool = False,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> None:
        self._config_path = resolve_file_path(config_path, label="config_path")
        if not isinstance(profile, str) or not profile.strip() or has_control_chars(profile):
            raise ValueError("OpenClaw profile must be a non-empty string without control characters")
        self._profile = profile
        self._cli_path = _resolve_cli_executable(cli_path)
        self._tokenless = tokenless
        self._headroom = headroom
        self._temperature = temperature
        self._seed = seed

    def configure(self, spec: OpenClawSandboxSpec) -> None:
        """Write one sandbox agent entry for this profile and recreate that sandbox."""
        workspace_root, testbed_dir = _validate_sandbox_spec(spec)
        resolved_spec = (
            spec
            if workspace_root == spec.workspace_root and testbed_dir == spec.testbed_dir
            else OpenClawSandboxSpec(
                agent_id=spec.agent_id,
                image_name=spec.image_name,
                workspace_root=workspace_root,
                testbed_dir=testbed_dir,
                agents_text=spec.agents_text,
            )
        )

        config = copy.deepcopy(load_openclaw_config(self._config_path))
        agent_list = self._ensure_agent_list(config)
        _apply_openclaw_stability_defaults(config, temperature=self._temperature, seed=self._seed)
        _configure_arm_plugins(config, tokenless=self._tokenless, headroom=self._headroom)
        _serialize_strict_json(config, context="OpenClaw config")

        # Pre-validate all host prerequisites before mutating the workspace or profile.
        if self._tokenless:
            _resolve_host_plugin_extension(_TOKENLESS_PLUGIN_ID, "--tokenless")
            for binary_name in _TOKENLESS_BINARY_NAMES:
                _resolve_host_tokenless_binary(binary_name)
        if self._headroom:
            _resolve_host_plugin_extension(_HEADROOM_PLUGIN_ID, "--headroom")

        reject_linked_ancestors(workspace_root, label="OpenClaw workspace")
        if is_link_or_junction(workspace_root):
            raise ValueError(f"OpenClaw workspace must not be a symlink or junction: {str(workspace_root)!r}")
        workspace_root.mkdir(parents=True, exist_ok=True)
        _write_agents(workspace_root, resolved_spec.agents_text)
        if self._tokenless:
            _expose_plugin_extension(self._config_path.parent, _TOKENLESS_PLUGIN_ID, "--tokenless")
            _inject_tokenless_binaries(workspace_root)
        else:
            _remove_stale_tokenless_artifacts(workspace_root)
        if self._headroom:
            # Headroom is a host-side context engine; unlike tokenless it needs no
            # in-sandbox binaries, so linking the extension is the whole injection.
            _expose_plugin_extension(self._config_path.parent, _HEADROOM_PLUGIN_ID, "--headroom")

        agent_entry: dict[str, object] | None = None
        deduped_entries: list[object] = []
        for item in agent_list:
            if isinstance(item, dict) and item.get("id") == resolved_spec.agent_id:
                if agent_entry is None:
                    agent_entry = item
                    deduped_entries.append(item)
                continue
            deduped_entries.append(item)
        agent_list[:] = deduped_entries
        if agent_entry is None:
            agent_entry = {"id": resolved_spec.agent_id, "name": resolved_spec.agent_id}
            agent_list.append(agent_entry)

        agent_entry.update(
            self._agent_entry(
                resolved_spec.agent_id,
                resolved_spec.image_name,
                workspace_root,
                testbed_dir,
            )
        )
        self._write_config(config)

        self.remove_agent_containers(resolved_spec.agent_id)
        self._check_agent_config(resolved_spec)

    def remove_agent_containers(self, agent_id: str) -> None:
        _validate_agent_id(agent_id)
        try:
            result = run_command(
                [self._cli_path, "--profile", self._profile, "sandbox", "recreate", "--agent", agent_id, "--force"],
                env=build_openclaw_profile_env(config_path=self._config_path),
                timeout=_SANDBOX_RECREATE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                _format_sandbox_timeout_error("recreate", agent_id, _SANDBOX_RECREATE_TIMEOUT_SECONDS, exc)
            ) from exc
        except OSError as exc:
            raise RuntimeError(_format_sandbox_os_error("recreate", agent_id, self._cli_path, exc)) from exc
        else:
            if result.returncode != 0:
                raise RuntimeError(_format_sandbox_command_error("recreate", agent_id, result))
        finally:
            self.remove_stale_agent_containers(agent_id)

    def remove_stale_agent_containers(self, agent_id: str) -> None:
        if not isinstance(agent_id, str) or not agent_id.strip() or has_control_chars(agent_id):
            logger.warning("OPENCLAW_STALE_SANDBOX_SKIPPED invalid_agent_id=%r", agent_id)
            return
        scope_key = build_openclaw_agent_scope_key(agent_id)
        try:
            result = run_command(
                ["docker", "ps", "-aq", "--filter", f"label={_OPENCLAW_SANDBOX_SESSION_LABEL}={scope_key}"],
                timeout=_SANDBOX_DOCKER_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "OPENCLAW_STALE_SANDBOX_LIST_FAILED agent_id=%s error=%s",
                agent_id,
                exc,
            )
            return
        if result.returncode != 0:
            logger.warning(
                "OPENCLAW_STALE_SANDBOX_LIST_FAILED agent_id=%s stderr=%s",
                agent_id,
                result.stderr.strip(),
            )
            return

        seen_ids: set[str] = set()
        container_ids: list[str] = []
        for raw_line in result.stdout.splitlines():
            cid = raw_line.strip()
            if not cid or cid.startswith("-") or cid in seen_ids:
                continue
            seen_ids.add(cid)
            container_ids.append(cid)
        if not container_ids:
            return

        try:
            remove_result = run_command(
                ["docker", "rm", "-f", *container_ids],
                timeout=_SANDBOX_DOCKER_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "OPENCLAW_STALE_SANDBOX_REMOVE_FAILED agent_id=%s containers=%s error=%s",
                agent_id,
                ",".join(container_ids),
                exc,
            )
            return
        if remove_result.returncode != 0:
            logger.warning(
                "OPENCLAW_STALE_SANDBOX_REMOVE_FAILED agent_id=%s containers=%s stderr=%s",
                agent_id,
                ",".join(container_ids),
                remove_result.stderr.strip(),
            )
            return

        logger.info(
            "OPENCLAW_STALE_SANDBOX_REMOVED agent_id=%s containers=%s",
            agent_id,
            ",".join(container_ids),
        )

    def _ensure_agent_list(self, config: dict[str, object]) -> list[object]:
        return _ensure_agent_list(config)

    def _agent_entry(
        self,
        agent_id: str,
        image_name: str,
        workspace_root: Path,
        testbed_dir: Path,
    ) -> dict[str, object]:
        docker_path = _DEFAULT_PATH_SUFFIX
        if self._tokenless:
            docker_path = f"{_TOKENLESS_RUNTIME_BIN_DIR}:{_DEFAULT_PATH_SUFFIX}"

        docker_config: dict[str, object] = {
            "image": image_name,
            "workdir": _WORKSPACE_PATH,
            "dangerouslyAllowExternalBindSources": True,
            "env": {
                "PATH": docker_path,
                "VIRTUAL_ENV": "/opt/miniconda3/envs/testbed",
                "PYTEST_ADDOPTS": f"-o cache_dir={_PYTEST_CACHE_DIR}",
                "HYPOTHESIS_STORAGE_DIRECTORY": _HYPOTHESIS_CACHE_DIR,
            },
            "setupCommand": _SETUP_COMMAND,
            "binds": [f"{testbed_dir}:{_TESTBED_MOUNT_PATH}:rw"],
        }

        return {
            "id": agent_id,
            "name": agent_id,
            "workspace": str(workspace_root),
            "sandbox": {
                "mode": "all",
                "backend": "docker",
                "scope": "agent",
                "workspaceAccess": "rw",
                "workspaceRoot": str(workspace_root),
                "docker": docker_config,
            },
        }

    def _write_config(self, config: dict[str, object]) -> None:
        _write_json_atomic(self._config_path, config, preserve_mode=True, default_mode=0o600)

    def _check_agent_config(self, spec: OpenClawSandboxSpec) -> None:
        try:
            result = run_command(
                [self._cli_path, "--profile", self._profile, "sandbox", "explain", "--agent", spec.agent_id, "--json"],
                env=build_openclaw_profile_env(config_path=self._config_path),
                timeout=_SANDBOX_EXPLAIN_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                _format_sandbox_timeout_error("explain", spec.agent_id, _SANDBOX_EXPLAIN_TIMEOUT_SECONDS, exc)
            ) from exc
        except OSError as exc:
            raise RuntimeError(_format_sandbox_os_error("explain", spec.agent_id, self._cli_path, exc)) from exc
        if result.returncode != 0:
            raise RuntimeError(_format_sandbox_command_error("explain", spec.agent_id, result))

        data = _extract_sandbox_explain_json(result.stdout, agent_id=spec.agent_id)
        sandbox = data.get("sandbox")
        _validate_explained_sandbox_config(sandbox, agent_id=spec.agent_id)
        workspace_root = sandbox.get("workspaceRoot") if isinstance(sandbox, dict) else None
        expected_workspace = resolve_directory_path(spec.workspace_root, label="workspace_root")
        expected_str = str(expected_workspace)
        matches_workspace = False
        if isinstance(workspace_root, str) and workspace_root.strip() and not has_control_chars(workspace_root):
            if workspace_root == expected_str:
                matches_workspace = True
            else:
                resolved_actual = _safe_resolve(Path(workspace_root))
                resolved_expected = _safe_resolve(expected_workspace)
                matches_workspace = resolved_actual is not None and resolved_actual == resolved_expected
        if not matches_workspace:
            raise RuntimeError(
                "OpenClaw sandbox explain does not reference the expected workspaceRoot "
                f"for {spec.agent_id}: {expected_workspace}"
            )
