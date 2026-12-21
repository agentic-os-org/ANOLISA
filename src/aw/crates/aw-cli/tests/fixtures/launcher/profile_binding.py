"""Compare static plans and actual tool decisions with explicit deployment bindings."""

import json
import os
from pathlib import Path
import tempfile

from instrumentation import call, config, node, python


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


def check_tool_policy(root: Path, policy: Path, runtime: str) -> None:
    root.mkdir(mode=0o700)
    env = dict(os.environ, HOME=str(root), XDG_RUNTIME_DIR=str(root))
    command = (python if runtime == "python" else node)(root, env)
    document = config(root, runtime, command)
    spec = document["spec"]
    spec["events"] = {}
    log = root / "calls"
    spec["providers"]["policy"]["config"]["log"] = str(log)
    binding = root / "deployment.json"
    deployment = {
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": document,
        "capabilities": {},
    }
    binding.write_text(json.dumps(deployment))
    args = ["--config", str(policy), "--binding", str(binding), "--agent", "app"]
    try:
        report = json.loads(call(root, env, "plan", *args).stdout)
        assert report["source_readiness"] == "unknown", report
        hook = report["hook_plan"]["hooks"]["tool.before"]
        owner = hook["control_owner"]
        assert owner["kind"] == runtime and owner["dispatches_steps"], hook
        (step,) = hook["steps"]
        assert step["dispatch_owner"] == owner["source_id"], step
        assert set(step["effects"]) == {"observe", "block"}, step
        assert not log.exists()

        # Both applications assert the allowed result and the SDK denial. Python
        # also exercises synchronous and asynchronous calls in explicit scopes.
        call(root, env, "run", *args)
        pairs = 5 if runtime == "python" else 1
        assert log.read_text().splitlines() == ["allow", "deny"] * pairs
        assert not (root / "native-deny").exists()

        if runtime == "python":
            # Prove the application reached its entry point on the successful run.
            started = root / "started"
            started.unlink()
            spec["agents"]["app"]["sdk"]["profiles"].append("fixture.second")
            binding.write_text(json.dumps(deployment))
            rejected = call(root, env, "plan", *args, ok=False)
            assert "tool.before" in rejected.stderr, rejected
            assert not rejected.stdout
            failed = call(root, env, "run", *args, ok=False)
            assert "requested effect" in failed.stderr, failed
            assert not started.exists(), "application started before admission"
            assert log.read_text().splitlines() == ["allow", "deny"] * pairs
    finally:
        endpoint = root / "state/aw.sock"
        if endpoint.exists():
            call(root, env, "service", "stop", "--socket", str(endpoint))


with tempfile.TemporaryDirectory(prefix="aw-profile-binding-") as directory:
    run_with_explicit_binding(Path(directory))

with tempfile.TemporaryDirectory(prefix="aw-shared-policy-") as directory:
    root = Path(directory)
    policy = root / "policy.yaml"
    policy.write_text("""apiVersion: aw/v1alpha2
providers: {}
hooks:
  tool.before:
    - id: check
      provider: policy
      operation: check
      effects: [observe, block]
      mode: enforce
""")
    for runtime in ("python", "js"):
        check_tool_policy(root / runtime, policy, runtime)
