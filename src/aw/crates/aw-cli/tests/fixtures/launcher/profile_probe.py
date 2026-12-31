"""Check generated files against offline admission and fresh SDK processes."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from instrumentation import SDK, call, config, node, python

VERIFY_PYTHON = """
import asyncio, sys
from pathlib import Path
from aw_sdk.profile_source import ProfileSource
from aw_sdk.transport import AwError

source = ProfileSource.probe(Path(sys.argv[1]).read_bytes())
source.install()
try:
    source.verify()
except AwError as error:
    assert sys.argv[2] == "drift" and error.code == "source_probe_fingerprint_mismatch", error
else:
    assert sys.argv[2] == "match"
finally:
    asyncio.run(source.teardown())
"""

VERIFY_NODE = """
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { ProfileSource } from "@anolisa/aw-sdk/profile-source";

const source = await ProfileSource.probe(readFileSync(process.argv[1]));
source.install();
try {
  if (process.argv[2] === "drift") {
    await assert.rejects(source.verify(), error =>
      (error.cause ?? error).code === "source_probe_fingerprint_mismatch");
  } else {
    await source.verify();
    assert.equal(source.state, "verified");
  }
} finally {
  await source.teardown();
}
"""


def scenario(root: Path, kind: str) -> None:
    app = root / "trusted app"
    app.mkdir()
    env = dict(os.environ, HOME=str(root), XDG_RUNTIME_DIR=str(root))
    runtime = "python" if kind == "python" else "js"
    command = (python if kind == "python" else node)(app, env)
    document = config(root, runtime, command)
    args = ["config", "profile", "--runtime", runtime]
    if kind == "python":
        env["PYTHONPATH"] = str(SDK / "python/src")
        source = app / "tools.py"
        source.write_text(
            'print("module diagnostics")\n'
            "class Tool:\n"
            "    @classmethod\n"
            "    async def run(cls, name, data):\n"
            "        return [x + 1 for x in data]\n"
        )
        args += [
            "--module",
            "tools",
            "--target",
            "Tool.run",
            "--call",
            "async",
            "--package",
            "aw-profile-fixture",
            "--interpreter",
            sys.executable,
            "--resolve-from",
            str(app / "app.py"),
        ]
        verify = [sys.executable, "-B", "-c", VERIFY_PYTHON]
    else:
        env.pop("NODE_OPTIONS")
        package = app / "node_modules/aw-profile-fixture"
        module = "aw-profile-fixture"
        if kind == "esm":
            module = "@example/tools/subpath"
            scoped = app / "node_modules/@example/tools"
            scoped.mkdir(parents=True)
            package = scoped
            (package / "package.json").write_text(
                json.dumps(
                    {
                        "name": "@example/tools",
                        "version": "1.0.0",
                        "exports": {"./subpath": {"import": "./run.mjs"}},
                    }
                )
            )
            source = package / "run.mjs"
            # SDK resolution must stay at the application after the initializer runs.
            source.write_bytes(
                b'process.chdir("..");\r\n'
                b"export function run(name, data) {\r\n  return data + 1;\r\n}\r\n"
            )
        else:
            source = package / "index.cjs"
            source.write_text(
                'console.log("module diagnostics");\n'
                'exports["run"] = (name, data) => data + 1;\n'
            )
        args += ["--module", module, "--target", "run", "--resolve-from", str(app)]
        verify = ["node", "--input-type=module", "-e", VERIFY_NODE]

    args += [
        "--id",
        "application.tools",
        "--tool-name-from",
        "arg.0",
        "--input-from",
        "arg.1",
        "--event",
        "tool.before",
        "--event",
        "tool.after",
    ]
    if kind == "cjs":
        simple = [
            "config",
            "profile",
            "--runtime",
            "js",
            "--module",
            module,
            "--target",
            "run",
        ]
        default = json.loads(call(app, env, *simple).stdout)
        assert default["id"] == "run"
        (tool,) = default["targets"]
        assert tool["call"] == "sync" and list(tool["hooks"]) == ["tool.before"]
        assert tool["fields"] == {
            "tool_name": {"const": "run"},
            "input": {"from": "arg.0", "codec": "json"},
        }
        for unsupported, name in (
            ("module.exports = input => input;", "default"),
            ("module.exports = Object.freeze({run: input => input});", "run"),
        ):
            saved = source.read_bytes()
            source.write_text(unsupported)
            rejected = call(app, env, *simple[:-1], name, ok=False)
            assert not rejected.stdout and "cannot wrap" in rejected.stderr
            source.write_bytes(saved)

        invalid = app / "bad-interpreter"
        invalid.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "with open(sys.argv[-1], 'w') as result:\n"
            "    json.dump({'digest': 'invalid', 'release': '1.0.0'}, result)\n"
        )
        invalid.chmod(0o700)
        for extra in (
            ["--id", "mcp.client.ts"],
            ["--input-from", "kwarg.data"],
            ["--tool-name", "run", "--tool-name-from", "arg.0"],
            ["--package", "other"],
            ["--interpreter", "/bin/true"],
            ["--interpreter", str(invalid)],
        ):
            rejected = call(app, env, *simple, *extra, "--output", "bad.json", ok=False)
            assert not rejected.stdout and not (app / "bad.json").exists()

    original = source.read_bytes()
    preview = call(root, env, *args)
    assert not preview.stderr and preview.stdout.endswith("\n"), preview
    profile = json.loads(preview.stdout)
    assert profile["origin"] == "custom" and profile["package"]["versions"] == "==1.0.0"
    (target,) = profile["targets"]
    assert target["fields"] == {
        "tool_name": {"from": "arg.0", "codec": "text"},
        "input": {"from": "arg.1", "codec": "json"},
        "result": {"from": "result", "codec": "json"},
    }
    assert source.read_bytes() == original and not (app / "__pycache__").exists()

    def generate(filename: str) -> Path:
        path = root / filename
        output = call(root, env, *args, "--output", filename)
        assert not output.stdout and stat.S_IMODE(path.stat().st_mode) == 0o600
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        document["spec"]["agents"]["app"]["sdk"] = {
            "profile_files": [{"path": str(path), "sha256": digest}]
        }
        config_path = root / "aw.json"
        config_path.write_text(json.dumps(document))
        config_path.chmod(0o600)
        call(root, env, "config", "validate", "--config", str(config_path))
        descriptor = call(
            root,
            env,
            "config",
            "descriptor",
            "--config",
            str(config_path),
            "--agent",
            "app",
        )
        binding = json.loads(descriptor.stdout)["instrumentation_profiles"]
        assert binding["profiles"] == {"application.tools": digest}
        assert binding["runtime"] == runtime
        assert not (root / "state").exists()
        return path

    def check(path: Path, expected: str) -> None:
        result = subprocess.run(
            [*verify, path, expected], cwd=app, env=env, timeout=15, capture_output=True
        )
        assert result.returncode == 0, result.stderr.decode()

    first = generate("tools.json")
    assert first.read_text() == preview.stdout
    check(first, "match")
    source.write_bytes(original.replace(b"+ 1", b"+ 20"))
    check(first, "drift")
    call(root, env, *args, "--output", first.name, ok=False)
    assert first.read_text() == preview.stdout
    updated = generate("updated.json")
    assert (
        json.loads(updated.read_bytes())["targets"][0]["code_sha256"]
        != target["code_sha256"]
    )
    check(updated, "match")


def node_exports(root: Path) -> None:
    app = root / "trusted app"
    env = dict(os.environ, HOME=str(root), XDG_RUNTIME_DIR=str(root))
    node(app, env)
    entry = app / "app.cjs"
    entry.write_text("""
const assert = require("node:assert/strict");
function check({ run }) {
  assert.equal(run({ command: "allow" }), "allow");
  assert.throws(() => run({ command: "deny" }), { name: "SourceDenied" });
}
check(require("aw-profile-fixture"));
if (process.argv[2] === "dual") import("aw-profile-fixture").then(check);
""")
    package = app / "node_modules/aw-profile-fixture"
    manifest = package / "package.json"
    metadata = json.loads(manifest.read_text())
    cjs = package / "index.cjs"
    implementation = "(input) => input.command"
    (package / "index.mjs").write_text(f"export const run = {implementation};")
    dual = {"import": "./index.mjs", "require": "./index.cjs"}

    def set_exports(exports: dict[str, str]) -> None:
        metadata["exports"] = exports
        manifest.write_text(json.dumps(metadata))

    args = [
        "config",
        "profile",
        "--runtime",
        "js",
        "--module",
        "aw-profile-fixture",
        "--target",
        "run",
        "--resolve-from",
        str(entry),
    ]

    def reject_exports() -> None:
        profile = root / "invalid.json"
        rejected = call(root, env, *args, "--output", str(profile), ok=False)
        assert not profile.exists() and not rejected.stdout
        assert "import" in rejected.stderr and "require" in rejected.stderr, rejected

    set_exports({"browser": "./index.mjs"})
    assert not call(root, env, *args, ok=False).stdout
    set_exports(dual)
    for invalid in (
        "exports.run = input => input.other;",
        "exports.other = input => input.command;",
        f"module.exports = Object.freeze({{ run: {implementation} }});",
    ):
        cjs.write_text(invalid)
        reject_exports()

    set_exports({"default": "./interop.mjs"})
    (package / "interop.mjs").write_text(
        f"export const run = {implementation};"
        'const api = { run: input => input.other }; export { api as "module.exports" };'
    )
    reject_exports()

    cjs.write_text(f"exports.run = {implementation};")
    for kind, exports in (("dual", dual), ("require", {"require": "./index.cjs"})):
        set_exports(exports)
        profile = root / f"{kind}.json"
        call(root, env, *args, "--output", str(profile))
        document = config(root, "js", ["node", str(entry), kind])
        log = root / f"{kind}.log"
        document["spec"]["providers"]["policy"]["config"]["log"] = str(log)
        digest = hashlib.sha256(profile.read_bytes()).hexdigest()
        document["spec"]["agents"]["app"]["sdk"] = {
            "profile_files": [{"path": str(profile), "sha256": digest}]
        }
        path = root / "aw.json"
        path.write_text(json.dumps(document))
        path.chmod(0o600)
        try:
            call(app, env, "run", "--config", str(path), "--agent", "app")
            routes = 2 if kind == "dual" else 1
            assert log.read_text().splitlines() == ["allow", "deny"] * routes
        finally:
            endpoint = root / "state/aw.sock"
            if endpoint.exists():
                call(app, env, "service", "stop", "--socket", str(endpoint))


with tempfile.TemporaryDirectory(prefix="aw-exports-") as directory:
    node_exports(Path(directory))

for language in ("python", "cjs", "esm"):
    with tempfile.TemporaryDirectory(prefix="aw-probe-") as directory:
        scenario(Path(directory), language)
