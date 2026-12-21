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
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from swe_runner.agents.openclaw.config import load_openclaw_config
from swe_runner.common.commands import run_command

logger = logging.getLogger(__name__)

_TESTBED_ENV_BIN = "/opt/miniconda3/envs/testbed/bin"
_WORKSPACE_PATH = "/workspace"
_TESTBED_MOUNT_PATH = "/testbed"
_RUNNER_SUPPORT_DIR = "/workspace/.runner"
_HOST_TOKENLESS_BIN_DIR = Path("/usr/share/tokenless/bin")
_HOST_TOKENLESS_EXTRA_BIN_DIRS = (
    Path.home() / ".local" / "bin",
    Path.home() / ".openclaw" / "extensions" / "tokenless" / "bin",
    Path.home() / ".openclaw" / "extensions" / "tokenless",
)
_HOST_OPENCLAW_EXTENSIONS_DIR = Path.home() / ".openclaw" / "extensions"
_TOKENLESS_RUNTIME_BIN_DIR = f"{_RUNNER_SUPPORT_DIR}/tokenless/bin"
# RTK runs as `tokenless rtk`, so Tokenless is the only helper binary.
_TOKENLESS_BINARY_NAMES = ("tokenless",)
_TOKENLESS_PLUGIN_ID = "tokenless"
_HEADROOM_PLUGIN_ID = "headroom"
# OpenClaw allows one plugin at a time in this slot. A profile that inherits a
# stale claim from the copied base config would silently run a context engine the
# caller never asked for, so every arm asserts the slot rather than assuming it.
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
    if temperature is not None and (isinstance(temperature, bool) or not math.isfinite(temperature)):
        raise RuntimeError(f"Invalid OpenClaw config: temperature must be a finite number, got {temperature!r}")
    if seed is not None and isinstance(seed, bool):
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
    workspace_root: Path
    testbed_dir: Path
    agents_text: str | None = None


def _write_agents(workspace: Path, agents_text: str | None) -> Path | None:
    if agents_text is None:
        return None
    agents_path = workspace / _AGENTS_FILE
    agents_path.write_text(f"{agents_text.rstrip()}\n", encoding="utf-8")
    return agents_path


def _iter_host_tokenless_binary_candidates(binary_name: str) -> Iterator[Path]:
    seen: set[Path] = set()

    path_match = shutil.which(binary_name)
    if path_match:
        candidate = Path(path_match)
        seen.add(candidate)
        yield candidate

    for candidate_dir in (_HOST_TOKENLESS_BIN_DIR, *_HOST_TOKENLESS_EXTRA_BIN_DIRS):
        candidate = candidate_dir / binary_name
        if candidate not in seen:
            seen.add(candidate)
            yield candidate

    if not _HOST_OPENCLAW_EXTENSIONS_DIR.is_dir():
        return

    for plugin_dir in sorted(_HOST_OPENCLAW_EXTENSIONS_DIR.iterdir()):
        if not plugin_dir.is_dir():
            continue
        for candidate in (plugin_dir / "bin" / binary_name, plugin_dir / binary_name):
            if candidate not in seen:
                seen.add(candidate)
                yield candidate


def _resolve_host_tokenless_binary(binary_name: str) -> Path:
    candidates = list(_iter_host_tokenless_binary_candidates(binary_name))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate

    searched = ", ".join(str(candidate) for candidate in candidates) or "<none>"
    raise RuntimeError(
        f"Executable Tokenless binary {binary_name!r} not found on host. "
        f"Ensure it is executable on PATH or in a known tokenless/OpenClaw plugin directory. Searched: {searched}"
    )


def _resolve_host_plugin_extension(plugin_id: str, cli_flag: str) -> Path:
    extension_dir = _HOST_OPENCLAW_EXTENSIONS_DIR / plugin_id
    if (extension_dir / "openclaw.plugin.json").is_file() or (extension_dir / "package.json").is_file():
        return extension_dir

    raise RuntimeError(
        f"OpenClaw plugin extension {plugin_id!r} not found on host: {extension_dir}. "
        f"Install it before running with {cli_flag}."
    )


def _expose_plugin_extension(profile_dir: Path, plugin_id: str, cli_flag: str) -> None:
    """Link a host-installed OpenClaw plugin into one per-instance profile.

    Globally installed plugins are not visible to a profile, so the extension has
    to be linked in explicitly. That is also what keeps the arms isolated: a
    profile without the link cannot load the plugin regardless of config leftovers.
    """
    source = _resolve_host_plugin_extension(plugin_id, cli_flag).resolve(strict=False)
    target = profile_dir / "extensions" / plugin_id
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.is_symlink():
        if target.resolve(strict=False) == source:
            return
        raise RuntimeError(f"OpenClaw {plugin_id} extension link already points elsewhere: {target}")
    if target.exists():
        raise RuntimeError(f"OpenClaw {plugin_id} extension path already exists and is not a symlink: {target}")

    target.symlink_to(source, target_is_directory=True)
    logger.info("OPENCLAW_EXTENSION_LINKED plugin=%s source=%s target=%s", plugin_id, source, target)


def _tokenless_binary_record(binary_name: str, source: Path, target: Path) -> dict[str, object]:
    return {
        "name": binary_name,
        "source": str(source),
        "source_exists": source.is_file(),
        "source_is_symlink": source.is_symlink(),
        "source_realpath": str(source.resolve(strict=False)),
        "copied": str(target),
        "copied_exists": target.is_file(),
        "copied_is_symlink": target.is_symlink(),
        "copied_size": target.stat().st_size if target.is_file() else None,
    }


def _inject_tokenless_binaries(workspace: Path) -> None:
    sources = {name: _resolve_host_tokenless_binary(name) for name in _TOKENLESS_BINARY_NAMES}
    tokenless_root = workspace / ".runner" / "tokenless"
    tokenless_target = tokenless_root / "bin"
    tokenless_target.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = []

    for binary_name, source in sources.items():
        logger.info("OPENCLAW_TOKENLESS_BINARY_RESOLVED name=%s path=%s", binary_name, source)
        target = tokenless_target / binary_name
        shutil.copy2(source, target)
        records.append(_tokenless_binary_record(binary_name, source, target))

    _write_json_atomic(
        tokenless_root / "injection.json",
        {"schema_version": 1, "binaries": records},
        context="OpenClaw tokenless injection manifest",
    )


def _serialize_strict_json(payload: dict[str, object], *, context: str) -> str:
    try:
        return json.dumps(payload, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Invalid {context}: non-JSON-compliant value: {exc}") from exc


def _write_json_atomic(path: Path, payload: dict[str, object], *, context: str = "OpenClaw config") -> None:
    """Serialize strict JSON and replace ``path`` atomically via a unique sibling temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = _serialize_strict_json(payload, context=context)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        tmp_path.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _plugins_section(config: dict[str, object]) -> dict[str, object]:
    plugins = config.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins must be an object")
    return plugins


def _enable_plugin(config: dict[str, object], plugin_id: str) -> dict[str, object]:
    plugins = _plugins_section(config)

    entries = plugins.setdefault("entries", {})
    if not isinstance(entries, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.entries must be an object")
    entry = entries.setdefault(plugin_id, {})
    if not isinstance(entry, dict):
        raise RuntimeError(f"Invalid OpenClaw config: plugins.entries.{plugin_id} must be an object")
    entry["enabled"] = True

    if "allow" in plugins:
        allowed_plugins = plugins["allow"]
        if not isinstance(allowed_plugins, list):
            raise RuntimeError("Invalid OpenClaw config: plugins.allow must be an array")
        if plugin_id not in allowed_plugins:
            allowed_plugins.append(plugin_id)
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


def _claim_context_engine_slot(config: dict[str, object], plugin_id: str) -> None:
    plugins = _plugins_section(config)
    slots = plugins.setdefault("slots", {})
    if not isinstance(slots, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.slots must be an object")
    slots[_CONTEXT_ENGINE_SLOT] = plugin_id


def _release_context_engine_slot(config: dict[str, object]) -> None:
    """Drop an inherited context-engine claim so an unrequested engine cannot load.

    The per-instance config is copied from the host config, which records whichever
    plugin last claimed the slot globally. Leaving that in place would let a
    baseline or tokenless run inherit a context engine and invalidate the comparison.
    """
    plugins = config.get("plugins")
    if plugins is None:
        return
    if not isinstance(plugins, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins must be an object")
    slots = plugins.get("slots")
    if slots is None:
        return
    if not isinstance(slots, dict):
        raise RuntimeError("Invalid OpenClaw config: plugins.slots must be an object")
    released = slots.pop(_CONTEXT_ENGINE_SLOT, None)
    if released is not None:
        logger.info("OPENCLAW_CONTEXT_ENGINE_SLOT_RELEASED inherited=%s", released)


def _ensure_agent_list(config: dict[str, object]) -> list[object]:
    agents = config.setdefault("agents", {})
    if not isinstance(agents, dict):
        raise RuntimeError("Invalid OpenClaw config: agents must be an object")
    agent_list = agents.setdefault("list", [])
    if not isinstance(agent_list, list):
        raise RuntimeError("Invalid OpenClaw config: agents.list must be an array")
    return agent_list


def validate_staged_openclaw_profile(
    staged_dir: Path,
    *,
    tokenless: bool = False,
    headroom: bool = False,
    temperature: float | None = None,
    seed: int | None = None,
) -> None:
    """Validate staged profile config and host prerequisites before replacing an active profile."""
    config = copy.deepcopy(load_openclaw_config(staged_dir / "openclaw.json"))
    _ensure_agent_list(config)
    _apply_openclaw_stability_defaults(config, temperature=temperature, seed=seed)
    if "plugins" in config and not isinstance(config["plugins"], dict):
        raise RuntimeError("Invalid OpenClaw config: plugins must be an object")
    if tokenless:
        _request_verbose_markers(_enable_plugin(config, _TOKENLESS_PLUGIN_ID))
    if headroom:
        _enable_plugin(config, _HEADROOM_PLUGIN_ID)
        _claim_context_engine_slot(config, _HEADROOM_PLUGIN_ID)
    else:
        _release_context_engine_slot(config)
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


class OpenClawSandboxManager:
    """Configure one sandbox agent inside one per-instance OpenClaw profile."""

    def __init__(
        self,
        *,
        config_path: Path,
        profile: str,
        cli_path: str = "openclaw",
        tokenless: bool = False,
        headroom: bool = False,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> None:
        self._config_path = config_path
        self._profile = profile
        self._cli_path = cli_path
        self._tokenless = tokenless
        self._headroom = headroom
        self._temperature = temperature
        self._seed = seed

    def configure(self, spec: OpenClawSandboxSpec) -> None:
        """Write one sandbox agent entry for this profile and recreate that sandbox."""
        spec.workspace_root.mkdir(parents=True, exist_ok=True)
        if not spec.testbed_dir.is_dir():
            raise RuntimeError(f"OpenClaw testbed bind source does not exist: {spec.testbed_dir}")

        config = load_openclaw_config(self._config_path)
        _write_agents(spec.workspace_root, spec.agents_text)
        if self._tokenless:
            _expose_plugin_extension(self._config_path.parent, _TOKENLESS_PLUGIN_ID, "--tokenless")
            _inject_tokenless_binaries(spec.workspace_root)
        if self._headroom:
            # Headroom is a host-side context engine; unlike tokenless it needs no
            # in-sandbox binaries, so linking the extension is the whole injection.
            _expose_plugin_extension(self._config_path.parent, _HEADROOM_PLUGIN_ID, "--headroom")

        agent_list = self._ensure_agent_list(config)
        _apply_openclaw_stability_defaults(config, temperature=self._temperature, seed=self._seed)
        if self._tokenless:
            _request_verbose_markers(_enable_plugin(config, _TOKENLESS_PLUGIN_ID))
        if self._headroom:
            _enable_plugin(config, _HEADROOM_PLUGIN_ID)
            _claim_context_engine_slot(config, _HEADROOM_PLUGIN_ID)
        else:
            _release_context_engine_slot(config)

        agent_entry = next(
            (item for item in agent_list if isinstance(item, dict) and item.get("id") == spec.agent_id),
            None,
        )
        if agent_entry is None:
            agent_entry = {"id": spec.agent_id, "name": spec.agent_id}
            agent_list.append(agent_entry)

        agent_entry.update(
            self._agent_entry(
                spec.agent_id,
                spec.image_name,
                spec.workspace_root,
                spec.testbed_dir,
            )
        )
        self._write_config(config)

        self.remove_agent_containers(spec.agent_id)
        self._check_agent_config(spec)

    def remove_agent_containers(self, agent_id: str) -> None:
        try:
            run_command(
                [self._cli_path, "--profile", self._profile, "sandbox", "recreate", "--agent", agent_id, "--force"],
                check=True,
                timeout=_SANDBOX_RECREATE_TIMEOUT_SECONDS,
            )
        finally:
            self.remove_stale_agent_containers(agent_id)

    def remove_stale_agent_containers(self, agent_id: str) -> None:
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

        container_ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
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
        _write_json_atomic(self._config_path, config)

    def _check_agent_config(self, spec: OpenClawSandboxSpec) -> None:
        result = run_command(
            [self._cli_path, "--profile", self._profile, "sandbox", "explain", "--agent", spec.agent_id, "--json"],
            check=True,
            timeout=_SANDBOX_EXPLAIN_TIMEOUT_SECONDS,
        )
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {spec.agent_id}") from exc
        # 合法 JSON 但非对象（CLI 出错/警告路径的合理输出）同样走既有错误路径
        if not isinstance(data, dict):
            raise RuntimeError(f"OpenClaw sandbox explain returned invalid JSON for {spec.agent_id}")

        sandbox = data.get("sandbox")
        workspace_root = sandbox.get("workspaceRoot") if isinstance(sandbox, dict) else None
        if workspace_root != str(spec.workspace_root):
            raise RuntimeError(
                "OpenClaw sandbox explain does not reference the expected workspaceRoot "
                f"for {spec.agent_id}: {spec.workspace_root}"
            )
