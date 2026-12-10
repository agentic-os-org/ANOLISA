"""Bind a native acceptance configuration to the one reviewed short policy."""

import copy
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any


FIXTURE = Path(__file__).resolve().parents[4] / "tests/fixtures/aw.v1alpha2.yaml"


def write(
    config: dict[str, Any],
    directory: Path,
    capabilities: dict[str, Any],
    targets: dict[str, Any] | None = None,
) -> Path:
    """Write private short-policy and deployment files without changing target wiring."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = FIXTURE.read_bytes()
    bound = copy.deepcopy(config)
    bound["spec"]["events"] = {}
    manifests = {}
    for package, capability in [("sec-core", "shell_scan"), ("tokenless", "tool_output_compression")]:
        source = "agent-sec-core" if package == "sec-core" else package
        path = FIXTURE.parents[4] / "providers" / source / "capabilities.json"
        manifests[package] = json.loads(path.read_bytes())
        binding = capabilities[capability]["provider"]
        bound["spec"]["providers"][package] = bound["spec"]["providers"].pop(binding)
    deployment = {
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": bound,
        "capabilities": manifests,
    }
    if targets is not None:
        deployment["targets"] = targets
    policy_path = directory / "aw.yaml"
    binding_path = directory / "aw.deployment.json"
    for path, content in [
        (policy_path, raw),
        (binding_path, json.dumps(deployment, sort_keys=True).encode()),
    ]:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
    return policy_path


def digest() -> str:
    """Identify the exact user-owned bytes consumed by every native target."""
    return hashlib.sha256(FIXTURE.read_bytes()).hexdigest()


SCENARIOS = (
    "shell_allowed",
    "shell_denied",
    "shell_required_failure",
    "shell_changed_after_check",
    "compression_adopted",
    "compression_recoverable_failure",
)


def record_tokenless(directory: Path, cli: Path) -> Path:
    """Record native requests and responses, with an optional per-case fault marker."""
    (directory / "tokenless-backend").symlink_to(cli.resolve())
    wrapper = directory / "tokenless-cli"
    wrapper.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("short_tokenless.py").read_text())
    wrapper.chmod(0o700)
    return wrapper
