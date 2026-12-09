"""Bind a native acceptance configuration to the one reviewed short policy."""

import copy
import hashlib
import json
import os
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
    deployment = {
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": bound,
        "capabilities": capabilities,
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
