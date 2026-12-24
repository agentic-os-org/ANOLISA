"""Build and install core and optional TypeScript SDK packages outside the repository."""

import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from semantic_contract import run as semantic
from event_contract import run as events
from source_contract import run as language_source


def run(command: list[str], cwd: Path, environment: dict[str, str]) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError(result.stdout)
    return result.stdout


def pack(package: Path, destination: Path, environment: dict[str, str]) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    run(["npm", "pack", "--pack-destination", str(destination)], package, environment)
    (artifact,) = destination.glob("*.tgz")
    return artifact


def check_session_tool_example(app: Path, environment: dict[str, str], binary: str) -> None:
    package = app / "node_modules" / "session-tools"
    package.mkdir()
    (package / "package.json").write_text(json.dumps({
        "name": package.name, "version": "1.0.0",
        "exports": {"import": "./index.mjs", "require": "./index.cjs"},
    }))
    implementation = "async function read(input) { return input; }"
    (package / "index.cjs").write_text(f"exports.read = {implementation};")
    esm = package / "index.mjs"
    esm.write_text("export async function read(value) { return value; }")
    command = ["node", "node_modules/@anolisa/aw-sdk/examples/session-tool/prepare.mjs",
               "session-tools#read", "arg.1"]
    env = dict(environment, AW_BINARY=str(Path(binary).resolve()))
    failed = subprocess.run(command, cwd=app, env=env, capture_output=True, text=True, timeout=20)
    assert failed.returncode != 0 and "source_probe_fingerprint_mismatch" in failed.stderr, failed.stderr
    assert not (app / ".aw-session-tool").exists()
    esm.write_text(f"export {implementation}")
    run(command, app, env)
    assert (app / ".aw-session-tool/bootstrap.json").is_file()


def assert_core_tarball_boundary(artifact: Path) -> None:
    with tarfile.open(artifact, "r:gz") as archive:
        names = [member.name for member in archive.getmembers() if member.isfile()]
    expected = {"package/" + path for path in """
        README.md package.json examples/application.mjs examples/custom-profile.mjs examples/language-source.mjs
        examples/file-worker.mjs examples/session-tool/prepare.mjs
        examples/libuv/attach.h examples/libuv/session.bpf.c examples/libuv/session.h examples/libuv/smoke.c
        dist/LICENSE dist/native/shared/scope.mjs dist/native/shared/transport.mjs dist/native/shared/tool-hooks.mjs
        dist/vendor/es-module-lexer/LICENSE dist/vendor/es-module-lexer/lexer.mjs
    """.split()}
    for stem in ("codex-gateway", "codex-worker", "configuration", "pi", "profile-preload",
                 "profile-source", "qoder", "sources", "task-scope", "tid-carrier"):
        expected.update(f"package/dist/{stem}.{ext}" for ext in ("mjs", "d.ts"))
    expected.update("package/dist/" + filename for filename in """
        admission.mjs approval.mjs async-publication.mjs client.mjs codex-worker-approval.mjs codex-worker-lifecycle.py codex-worker-rpc.mjs
        control.mjs deployment.mjs execution-context.mjs index.d.ts profile-call.mjs profile-callable.mjs
        profile-connection.mjs profile-eval.mjs profile-loader.mjs profile-patch.mjs
        profile-set.mjs profile-worker.mjs source-helpers.mjs source-mutation.mjs
        source-profile.mjs transport.mjs tid-carrier.c tid_session_abi.h
    """.split())
    assert set(names) == expected, f"unexpected core package contents: {sorted(set(names) ^ expected)}"


def main(binary: str, packages: tuple[Path, Path, Path, Path, Path] | None = None) -> None:
    sdk = Path(__file__).resolve().parents[1]
    core_package = sdk / "typescript"
    adapters = sdk / "typescript-adapters"
    environment = dict(os.environ, AW_TEST_BINARY=str(Path(binary).resolve()))
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        test_futures = [
            pool.submit(
                run,
                ["node", "--test", *map(str, sorted(test_dir.glob("*.test.mjs")))],
                test_dir.parent,
                environment,
            )
            for test_dir in (
                core_package / "tests",
                adapters / "qoder/tests",
                adapters / "pi/tests",
                adapters / "deepseek-harness/tests",
            )
        ]
        for future in test_futures:
            future.result()
    with tempfile.TemporaryDirectory(prefix="aw-sdk-package-") as temporary:
        root = Path(temporary)
        # npm's cache stays private and needs no registry access for these tarballs.
        environment["npm_config_cache"] = str(root / "cache")
        if packages is None:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                core_f = pool.submit(pack, core_package, root / "pack-core", environment)
                qoder_f = pool.submit(pack, adapters / "qoder", root / "pack-qoder", environment)
                pi_f = pool.submit(pack, adapters / "pi", root / "pack-pi", environment)
                dsh_f = pool.submit(pack, adapters / "deepseek-harness", root / "pack-dsh", environment)
                openclaw_f = pool.submit(pack, adapters / "openclaw", root / "pack-openclaw", environment)
                openclaw_artifact = openclaw_f.result()
                dsh_artifact = dsh_f.result()
                core_artifact = core_f.result()
                qoder_artifact = qoder_f.result()
                pi_artifact = pi_f.result()
        else:
            core_artifact, qoder_artifact, pi_artifact, dsh_artifact, openclaw_artifact = packages
        assert_core_tarball_boundary(core_artifact)
        core_root = root / "core-app"
        core_root.mkdir(mode=0o700)
        run(
            [
                "npm",
                "install",
                "--offline",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--prefix",
                str(core_root),
                str(core_artifact),
            ],
            core_root,
            environment,
        )
        check_session_tool_example(core_root, environment, binary)
        # Observe transitive imports from the public root in a fresh Node process.
        loader = core_root / "check-root.mjs"
        loader.write_text("""export async function resolve(specifier, context, next) {
  const result = await next(specifier, context);
  if (result.url.includes('/dist/codex-')) throw Error('eager Codex import: ' + result.url);
  return result;
}
""")
        run(["node", "--experimental-loader", str(loader), "--input-type=module", "-e",
             "import '@anolisa/aw-sdk'"], core_root, environment)
        # Core-only install passes semantic, event and language-source contracts and gives
        # clear installation guidance when optional framework adapters are absent.
        semantic_consumer = core_root / "semantic-consumer.mjs"
        shutil.copyfile(sdk / "tests/semantic-consumer.mjs", semantic_consumer)
        event_consumer = core_root / "event-consumer.mjs"
        shutil.copyfile(sdk / "tests/event-consumer.mjs", event_consumer)
        source_consumer = core_root / "source-consumer.mjs"
        shutil.copyfile(sdk / "tests/source-consumer.mjs", source_consumer)

        missing_check = core_root / "missing-adapters.mjs"
        missing_check.write_text(
            """import assert from 'node:assert/strict';
import { Instance } from '@anolisa/aw-sdk';
import { AsyncSessionCarrier, TidCarrier } from '@anolisa/aw-sdk/tid-carrier';
const carrier = new AsyncSessionCarrier(() => true);
assert.throws(() => carrier.bindCallback(assert.fail),
              { code: 'tid_carrier_session_unacknowledged' });
await assert.rejects(carrier.runTool({}, 'test-key', assert.fail),
                     { code: 'tid_carrier_session_unacknowledged' });
assert.throws(() => TidCarrier.fromBpfPin('/map', '/registry'),
              { code: 'tid_carrier_native_unavailable' });
import { startCodexWorker } from '@anolisa/aw-sdk/codex-worker';
assert.equal(typeof startCodexWorker, 'function');
import { LanguageSource } from '@anolisa/aw-sdk/sources';
import { ProfileSource } from '@anolisa/aw-sdk/profile-source';
import { runPiWorker } from '@anolisa/aw-sdk/pi';
import { qoderOptions, createQoderBridge } from '@anolisa/aw-sdk/qoder';
assert.equal(typeof Instance, 'function');
assert.equal(typeof LanguageSource, 'function');
assert.equal(typeof ProfileSource.probe, 'function');
assert.throws(
  () => qoderOptions({}, {}),
  (error) => error.code === 'optional_adapter_not_installed' && error.message.includes('@anolisa/aw-sdk-qoder'),
);
await assert.rejects(
  createQoderBridge({ configFile: '/tmp/aw.json', query() {} }),
  (error) => error.code === 'optional_adapter_not_installed' && error.message.includes('@anolisa/aw-sdk-qoder'),
);
await assert.rejects(
  runPiWorker({ application: '/tmp/worker.mjs', configFile: '/tmp/aw.json' }),
  (error) => error.code === 'optional_adapter_not_installed' && error.message.includes('@anolisa/aw-sdk-pi'),
);
"""
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            contract_futures = [
                pool.submit(
                    semantic, binary, ["node", str(semantic_consumer)], core_root, environment
                ),
                pool.submit(
                    events, binary, ["node", str(event_consumer)], core_root, environment
                ),
                pool.submit(
                    language_source, binary, ["node", str(source_consumer)], core_root, environment
                ),
                pool.submit(run, ["node", str(missing_check)], core_root, environment),
            ]
            for future in contract_futures:
                future.result()

        # Install optional framework adapter tarballs alongside core and verify compatibility.
        run(
            [
                "npm",
                "install",
                "--offline",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--prefix",
                str(core_root),
                str(qoder_artifact),
                str(pi_artifact),
                str(dsh_artifact),
                str(openclaw_artifact),
            ],
            core_root,
            environment,
        )
        deployment = json.loads((sdk / "tests/fixtures/deployment.json").read_text())[
            "configuration"
        ]
        deployment["spec"]["daemon"]["state_dir"] = str(root / "state")
        config = root / "deployment-config.json"
        config.write_text(json.dumps(deployment))
        config.chmod(0o600)
        descriptor = root / "deployment.json"
        descriptor.write_text(
            run(
                [
                    str(Path(binary).resolve()),
                    "config",
                    "descriptor",
                    "--config",
                    str(config),
                    "--agent",
                    "app",
                    "--profile",
                    "qoder-public-hooks",
                ],
                root,
                environment,
            )
        )
        descriptor.chmod(0o600)
        pi_deployment = json.loads((sdk / "tests/fixtures/deployment.json").read_text())[
            "configuration"
        ]
        pi_deployment["spec"]["agents"]["app"]["adapter"] = "pi"
        pi_deployment["spec"]["daemon"]["state_dir"] = str(root / "state")
        pi_config = root / "pi-config.json"
        pi_config.write_text(json.dumps(pi_deployment))
        pi_config.chmod(0o600)
        pi_descriptor = root / "pi-deployment.json"
        pi_descriptor.write_text(
            run(
                [
                    str(Path(binary).resolve()),
                    "config",
                    "descriptor",
                    "--config",
                    str(pi_config),
                    "--agent",
                    "app",
                    "--profile",
                    "pi-worker-hooks",
                ],
                root,
                environment,
            )
        )
        pi_descriptor.chmod(0o600)
        pi_worker = root / "pi-worker.mjs"
        pi_worker.write_text("export function createSession() {}\n")
        consumer = core_root / "consumer.mjs"
        consumer.write_text(
            """import assert from 'node:assert/strict';
import { Instance } from '@anolisa/aw-sdk';
import { runPiWorker } from '@anolisa/aw-sdk/pi';
import { createDeepSeekBridge } from '@anolisa/aw-sdk-deepseek-harness';
import { installOpenClawExecApprovals } from '@anolisa/aw-sdk-openclaw';
assert.equal(typeof installOpenClawExecApprovals, 'function');
import '@anolisa/aw-sdk-deepseek-harness/preload';
assert.equal(typeof createDeepSeekBridge, 'function');
import { runPiWorker as directPiWorker } from '@anolisa/aw-sdk-pi';
import { qoderOptions, createQoderBridge } from '@anolisa/aw-sdk/qoder';
import {
  qoderOptions as directQoderOptions,
  createQoderBridge as directQoderBridge,
  qoderProfile, qoderCapabilities, qoderInstallRoutes,
} from '@anolisa/aw-sdk-qoder';
assert.equal(typeof createQoderBridge, 'function');
assert.equal(typeof directQoderBridge, 'function');
assert.equal(qoderProfile.version, 'public-hooks/v1');
assert.deepEqual(qoderCapabilities(false).events['tool.after'], ['observe','replace_result']);
assert(qoderInstallRoutes({events:{},hooks:[]}, false));
assert.equal(typeof runPiWorker, 'function');
assert.equal(typeof directPiWorker, 'function');
const instance = new Instance({endpoint: process.argv[2], target:'app',
  availability:'native_fallback', capabilities:{}, install:()=>true});
assert.equal(await instance.connect(),false);
const task=await instance.task();
const native={model:'application-model', hooks:{}};
assert.equal(qoderOptions(task,native).options.model,native.model);
assert.equal(directQoderOptions(task,native).options.model,native.model);
await task.close(); await instance.close();
for (const factory of [createQoderBridge, directQoderBridge]) {
  const bridge = await factory({configFile:process.argv[3], descriptorFile:process.argv[4],
    availability:'required', executable:'/missing/aw',
    query(){ throw new Error('native Query must not start'); }});
  await bridge.close();
}
for (const runner of [runPiWorker, directPiWorker]) {
  await assert.rejects(
    runner({application:process.argv[5], configFile:process.argv[6],
      descriptorFile:process.argv[7], executable:'/missing/aw', automatic:true}),
    /Cannot resolve installed @earendil-works\\/pi-coding-agent/,
  );
}
"""
        )
        run(
            [
                "node",
                # Exercise Node 22.0–22.11 ESM loading on current CI runtimes.
                "--no-experimental-require-module",
                str(consumer),
                str(root / "missing.sock"),
                str(config),
                str(descriptor),
                str(pi_worker),
                str(pi_config),
                str(pi_descriptor),
            ],
            core_root,
            environment,
        )
    print(json.dumps({"status": "passed", "package": "typescript"}))


if __name__ == "__main__":
    main(sys.argv[1])
