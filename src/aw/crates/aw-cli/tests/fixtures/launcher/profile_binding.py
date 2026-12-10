"""Run an SDK profile with a short policy and an explicitly named deployment binding."""

import json
import os
from pathlib import Path
import tempfile

from instrumentation import call, config, python


def run_with_explicit_binding(root: Path) -> None:
    env = dict(os.environ, HOME=str(root), XDG_RUNTIME_DIR=str(root))
    command = python(root, env)
    (root / "app.py").write_text("print('profile started')\n")
    document = config(root, "python", command)
    document["spec"]["events"] = {}
    binding = root / "explicit-binding.json"
    binding.write_text(json.dumps({
        "apiVersion": "aw-deployment/v1alpha1", "configuration": document, "capabilities": {},
    }))
    policy = root / "policy.yaml"
    policy.write_text("apiVersion: aw/v1alpha2\nproviders: {}\n")
    try:
        output = call(root, env, "run", "--config", str(policy), "--binding", str(binding), "--agent", "app")
        assert output.stdout.strip() == "profile started", output
    finally:
        endpoint = root / "state/aw.sock"
        if endpoint.exists():
            call(root, env, "service", "stop", "--socket", str(endpoint))


with tempfile.TemporaryDirectory(prefix="aw-profile-binding-") as directory:
    run_with_explicit_binding(Path(directory))
