"""Freeze benchmark inputs and collect reproducibility metadata."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import stat
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

MAX_JSON_DEPTH = 128


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("campaign JSON requires finite numbers")
    return number


def _check_depth(value: Any) -> None:
    # Decoder recursion limits vary across Python versions.
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if not isinstance(item, (dict, list)):
            continue
        if depth > MAX_JSON_DEPTH:
            raise ValueError("campaign JSON exceeds nesting limit")
        children = item.values() if isinstance(item, dict) else item
        pending.extend(
            (child, depth + 1) for child in children if isinstance(child, (dict, list))
        )


def read_json(path: Path) -> dict[str, Any]:
    """Read one JSON object."""
    try:
        value = json.loads(
            path.read_text(encoding="utf-8-sig"),
            parse_constant=_finite_number,
            parse_float=_finite_number,
        )
    except RecursionError as error:
        raise ValueError("campaign JSON exceeds nesting limit") from error
    _check_depth(value)
    if not isinstance(value, dict):
        raise TypeError(f"expected a JSON object: {path}")
    return value


def _check_parents(path: Path) -> list[Path]:
    """Validate ancestors from the root and return missing directories in order."""
    missing = []
    for parent in reversed(path.parents):
        if not os.path.lexists(parent):
            missing.append(parent)
            continue
        # System aliases such as macOS /tmp may anchor a real directory tree.
        system_alias = parent.parent == Path("/") or parent == Path("/var/run")
        if (parent.is_symlink() and not system_alias) or not parent.is_dir():
            raise ValueError(f"expected a real directory: {parent}")
    return missing


def _output_mode(path: Path) -> int | None:
    """Require a real output directory and regular file at the destination."""
    missing = _check_parents(path)
    # Even a system alias cannot be the staging directory itself.
    if path.parent.is_symlink():
        raise ValueError(f"expected a real directory: {path.parent}")
    for parent in missing:
        parent.mkdir(exist_ok=True)
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise ValueError(f"expected a real output directory: {parent}")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"expected a regular output file: {path}")
    return mode & 0o777


def write_json(path: Path, value: dict[str, Any]) -> None:
    """Publish a complete JSON checkpoint by same-directory atomic replacement."""
    _check_depth(value)
    payload = json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n"
    mode = _output_mode(path)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    created = False
    try:
        # Exclusive creation preserves the normal output umask and prevents
        # concurrent writers in the same process from sharing a staging file.
        with temporary.open("x", encoding="utf-8") as handle:
            created = True
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            temporary.chmod(mode)
        temporary.replace(path)
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def sha256(path: Path) -> str | None:
    """Return a file digest, preserving missing artifacts as missing."""
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def observes_mock_server(config_path: Path) -> bool:
    """Return whether AgentSight will attach to the Python/OpenSSL mock server."""
    try:
        if not config_path.is_file():
            return False
        config = read_json(config_path)
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(config, dict):
        return False
    cmdline = config.get("cmdline")
    if not isinstance(cmdline, dict):
        return False
    allow = cmdline.get("allow")
    if not isinstance(allow, list):
        return False
    for entry in allow:
        if not isinstance(entry, dict):
            continue
        rule = entry.get("rule")
        if not isinstance(rule, list) or not all(
            isinstance(pattern, str) for pattern in rule
        ):
            continue
        if any("mock_llm_server.py" in pattern for pattern in rule):
            return True
    return False


def command_version(command: list[str]) -> str | None:
    """Capture the first successful version line without failing collection."""
    text = command_output(command)
    return text.splitlines()[0] if text else None


def command_output(command: list[str]) -> str | None:
    """Capture successful UTF-8 output; failed optional probes are unavailable."""
    try:
        result = subprocess.run(command, capture_output=True, timeout=5, check=False)
        if result.returncode != 0:
            return None
        text = (result.stdout or result.stderr).decode("utf-8")
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n").strip() or None


def _input_file(path: Path, label: str) -> Path:
    _check_parents(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    return path


def _source_config(source: Any) -> Path | None:
    if source is None:
        return None
    if not isinstance(source, (str, Path)) or not str(source).strip():
        raise ValueError("source_config must be a file path")
    return _input_file(Path(source), "source_config")


def _required_digest(path: Path, label: str) -> str:
    """A configured input must still be readable after path validation."""
    try:
        digest = sha256(path)
    except OSError as error:
        raise ValueError(f"cannot read {label}: {path}") from error
    if not digest:
        raise ValueError(f"cannot hash {label}: {path}")
    return digest


def frozen_inputs(campaign_path: Path, campaign: dict[str, Any]) -> dict[str, Any]:
    """Build the immutable campaign identity used to detect configuration drift."""
    # campaign.py and run_campaign.py call campaign_config.validate_campaign
    # for baseline + optimized. Keep nonempty mapping and path checks for direct callers.
    configured = campaign.get("versions")
    if not isinstance(configured, dict) or not configured:
        raise ValueError("versions must be a nonempty object")
    # Check the entire input set before reading configs or hashing any files.
    _input_file(campaign_path, "campaign")
    inputs = {}
    for name, version in configured.items():
        if not isinstance(version, dict) or not version:
            raise ValueError(f"{name} version must be a nonempty object")
        binary = _input_file(Path(version["binary"]), "binary")
        config = _input_file(Path(version["config"]), "config")
        inputs[name] = binary, config, _source_config(version.get("source_config"))

    versions: dict[str, Any] = {}
    for name, (binary, config, source) in inputs.items():
        version = configured[name]
        if not observes_mock_server(config):
            raise ValueError(
                f"{name} config must discover *mock_llm_server.py* for OpenSSL capture"
            )
        versions[name] = {
            "commit": version.get("commit"),
            "binary": str(binary.resolve()),
            "binary_sha256": _required_digest(binary, "binary"),
            "binary_capabilities": command_version(["getcap", str(binary)]),
            "config": str(config.resolve()),
            "config_sha256": _required_digest(config, "config"),
            "source_config": str(source.resolve()) if source else None,
            "source_config_sha256": (
                _required_digest(source, "source_config") if source else None
            ),
            "db": str(Path(version["db"]).resolve()),
            "metrics_file": (
                str(Path(version["metrics_file"]).resolve())
                if version.get("metrics_file")
                else None
            ),
            "log_file": (
                str(Path(version["log_file"]).resolve())
                if version.get("log_file")
                else None
            ),
        }
    return {
        "campaign": str(campaign_path.resolve()),
        "campaign_sha256": _required_digest(campaign_path, "campaign"),
        "comparison_mode": campaign.get("comparison_mode", "ab_comparison"),
        "versions": versions,
        "thresholds": campaign["thresholds"],
    }


def _host_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


def environment_manifest(
    campaign_path: Path, campaign: dict[str, Any]
) -> dict[str, Any]:
    """Collect host, tool, binary, and frozen-threshold evidence."""
    governor_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    try:
        btf_available = Path("/sys/kernel/btf/vmlinux").is_file()
    except OSError:
        btf_available = False
    mem_total = next(
        (
            line.split(":", 1)[1].strip()
            for line in (_host_text(Path("/proc/meminfo")) or "").splitlines()
            if line.startswith("MemTotal:")
        ),
        None,
    )
    return {
        "schema_version": 1,
        "collected_at_unix": time.time(),
        "frozen": frozen_inputs(campaign_path, campaign),
        "host": {
            "node": platform.node(),
            "machine": platform.machine(),
            "kernel": platform.release(),
            "platform": platform.platform(),
            "cpu": command_output(["lscpu", "--json"]),
            "memory_total": mem_total,
            "cpu_governor": _host_text(governor_path),
            "cgroup": _host_text(Path("/proc/self/cgroup")),
            "btf_available": btf_available,
        },
        "tools": {
            "python": platform.python_version(),
            "cargo": command_version(["cargo", "--version"]),
            "k6": command_version(["k6", "version"]),
            "h2load": command_version(["h2load", "--version"]),
            "openssl": command_version(["openssl", "version"]),
        },
    }


def ensure_manifest(
    results_root: Path, campaign_path: Path, campaign: dict[str, Any]
) -> None:
    """Create the manifest once and reject later binary/config drift."""
    path = results_root / "manifest.json"
    current = environment_manifest(campaign_path, campaign)
    if _output_mode(path) is not None:
        existing = read_json(path)
        if existing.get("frozen") != current["frozen"]:
            raise ValueError(
                "campaign, binary, config, or thresholds changed after freeze"
            )
        return
    write_json(path, current)
